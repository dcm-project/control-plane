// Package machinevm validates DCM's vm request against a pinned UDLM contract.
package machinevm

import (
	"embed"
	"encoding/json"
	"fmt"
	"regexp"
	"strings"
	"sync"

	"github.com/dlclark/regexp2"
	"github.com/santhosh-tekuri/jsonschema/v6"
)

const (
	// UDLMCommit is the exact UDLM source revision for the embedded schema bundle.
	UDLMCommit = "b873489e5fca41c9fced2bda72853935165a1d15"

	// MachineVersion is the Machine base version used to compile Machine.VM.
	MachineVersion = "2.9.0"

	// MachineVMVersion is the pinned Machine.VM class version.
	MachineVMVersion = "2.6.0"

	// ServiceTypeName is DCM's existing VM service type identifier.
	ServiceTypeName = "vm"

	// ResourceType and TypeRef identify the UDLM schema DCM applies to vm fields.
	ResourceType = "Machine.VM"
	TypeRef      = "https://udlm.dev/registry/udlm/1.0/Machine.VM/2.6.0"

	commonElementsSchemaRef = "https://udlm.dev/registry/udlm/1.0/common-elements.schema.json"
	dataReferenceSchemaRef  = "https://udlm.dev/registry/udlm/1.0/data-reference.schema.json"
)

// schemaBundle contains the generated Machine.VM schema and its referenced
// schemas from UDLMCommit. Keeping them together avoids runtime schema downloads.
//
//go:embed 2.6.0/*.json
var schemaBundle embed.FS

var (
	vmNamePattern = regexp.MustCompile(`^[a-z0-9]([-a-z0-9]*[a-z0-9])?$`)
	loadSchema    sync.Once
	vmFields      *jsonschema.Schema
	loadSchemaErr error
)

// ValidateDCMSpec validates the resolved DCM vm envelope and its UDLM fields.
// It is called after CatalogItem defaults and user values have been merged.
func ValidateDCMSpec(spec map[string]any) error {
	if spec == nil {
		return fmt.Errorf("spec must be an object")
	}
	if err := validateEnvelope(spec); err != nil {
		return err
	}

	fields, ok := spec["fields"].(map[string]any)
	if !ok {
		return fmt.Errorf("spec.fields must be an object")
	}

	loadSchema.Do(initializeMachineVMSchema)
	if loadSchemaErr != nil {
		return fmt.Errorf("load pinned UDLM %s schema from commit %s: %w", ResourceType, UDLMCommit, loadSchemaErr)
	}
	if err := vmFields.Validate(fields); err != nil {
		return fmt.Errorf("spec.fields does not satisfy UDLM %s/%s: %w", ResourceType, MachineVMVersion, err)
	}
	if err := validateV1AuthorizedKeys(fields); err != nil {
		return err
	}
	return nil
}

func validateV1AuthorizedKeys(fields map[string]any) error {
	rawKeys, exists := fields["authorized_keys"]
	if !exists {
		return nil
	}
	keys, ok := rawKeys.([]any)
	if !ok {
		return nil // The pinned UDLM schema has already rejected the wrong type.
	}
	if len(keys) > 1 {
		return fmt.Errorf("spec.fields.authorized_keys supports at most one inline public key in v1")
	}
	for index, rawKey := range keys {
		key, ok := rawKey.(map[string]any)
		if !ok {
			return nil // The pinned UDLM schema has already rejected the wrong type.
		}
		if _, exists := key["credential_ref"]; exists {
			return fmt.Errorf("spec.fields.authorized_keys[%d].credential_ref is not supported in v1; use public_key", index)
		}
	}
	return nil
}

// IsReservedFieldPath reports whether a CatalogItem attempts to set a DCM-owned
// envelope value instead of a field within the UDLM Machine.VM spec.
func IsReservedFieldPath(path string) bool {
	path = strings.TrimPrefix(path, "spec.")
	root, _, _ := strings.Cut(path, ".")
	return root == "service_type" || root == "resource_type" || root == "type_ref"
}

// IsVMEnvelopeField reports whether path addresses a DCM-owned VM binding.
func IsVMEnvelopeField(path string) bool {
	path = strings.TrimPrefix(path, "spec.")
	root, _, _ := strings.Cut(path, ".")
	return root == "resource_type" || root == "type_ref"
}

func validateEnvelope(spec map[string]any) error {
	allowedProperties := map[string]struct{}{
		"service_type":  {},
		"metadata":      {},
		"resource_type": {},
		"type_ref":      {},
		"fields":        {},
	}
	for name := range spec {
		if _, ok := allowedProperties[name]; !ok {
			return fmt.Errorf("unsupported DCM vm request field %q", name)
		}
	}

	serviceType, ok := spec["service_type"].(string)
	if !ok || serviceType != ServiceTypeName {
		return fmt.Errorf("spec.service_type must be %q", ServiceTypeName)
	}
	resourceType, ok := spec["resource_type"].(string)
	if !ok || resourceType != ResourceType {
		return fmt.Errorf("spec.resource_type must be %q", ResourceType)
	}
	typeRef, ok := spec["type_ref"].(string)
	if !ok || typeRef != TypeRef {
		return fmt.Errorf("spec.type_ref must be %q", TypeRef)
	}
	if err := validateMetadata(spec["metadata"]); err != nil {
		return err
	}
	return nil
}

func validateMetadata(raw any) error {
	metadata, ok := raw.(map[string]any)
	if !ok {
		return fmt.Errorf("spec.metadata must be an object")
	}
	for name := range metadata {
		if name != "name" && name != "labels" {
			return fmt.Errorf("unsupported VM metadata field %q", name)
		}
	}
	name, ok := metadata["name"].(string)
	if !ok || len(name) == 0 || len(name) > 63 || !vmNamePattern.MatchString(name) {
		return fmt.Errorf("spec.metadata.name must be a DNS label with 1 to 63 characters")
	}
	if rawLabels, exists := metadata["labels"]; exists {
		labels, ok := rawLabels.(map[string]any)
		if !ok {
			return fmt.Errorf("spec.metadata.labels must be an object of string values")
		}
		for key, value := range labels {
			if _, ok := value.(string); !ok {
				return fmt.Errorf("spec.metadata.labels[%q] must be a string", key)
			}
		}
	}
	return nil
}

func initializeMachineVMSchema() {
	compiler := jsonschema.NewCompiler()
	compiler.UseRegexpEngine(compileUDLMRegexp)
	resources := []struct {
		path string
		uri  string
	}{
		{path: "2.6.0/common-elements.schema.json", uri: commonElementsSchemaRef},
		{path: "2.6.0/data-reference.schema.json", uri: dataReferenceSchemaRef},
	}

	for _, resource := range resources {
		data, err := schemaBundle.ReadFile(resource.path)
		if err != nil {
			loadSchemaErr = fmt.Errorf("read %s: %w", resource.path, err)
			return
		}
		var document map[string]any
		if err := json.Unmarshal(data, &document); err != nil {
			loadSchemaErr = fmt.Errorf("parse %s: %w", resource.path, err)
			return
		}
		if err := compiler.AddResource(resource.uri, document); err != nil {
			loadSchemaErr = fmt.Errorf("register %s: %w", resource.path, err)
			return
		}
	}
	classDocumentData, err := schemaBundle.ReadFile("2.6.0/machine.vm.json")
	if err != nil {
		loadSchemaErr = fmt.Errorf("read 2.6.0/machine.vm.json: %w", err)
		return
	}
	var classDocument map[string]any
	if err := json.Unmarshal(classDocumentData, &classDocument); err != nil {
		loadSchemaErr = fmt.Errorf("parse 2.6.0/machine.vm.json: %w", err)
		return
	}
	specDocument, ok := classDocument["spec"].(map[string]any)
	if !ok {
		loadSchemaErr = fmt.Errorf("pinned class schema has no spec object")
		return
	}
	if err := compiler.AddResource(TypeRef, specDocument); err != nil {
		loadSchemaErr = fmt.Errorf("register Machine.VM spec: %w", err)
		return
	}

	classSchema, err := compiler.Compile(TypeRef)
	if err != nil {
		loadSchemaErr = fmt.Errorf("compile Machine.VM spec schema: %w", err)
		return
	}
	vmFields = classSchema
}

type udlmRegexp regexp2.Regexp

func (re *udlmRegexp) MatchString(value string) bool {
	matched, err := (*regexp2.Regexp)(re).MatchString(value)
	return err == nil && matched
}

func (re *udlmRegexp) String() string {
	return (*regexp2.Regexp)(re).String()
}

func compileUDLMRegexp(pattern string) (jsonschema.Regexp, error) {
	compiled, err := regexp2.Compile(pattern, regexp2.ECMAScript)
	if err != nil {
		return nil, err
	}
	return (*udlmRegexp)(compiled), nil
}
