// Package udlm contains the Go representation for the pinned UDLM VM fields.
package udlm

// MachineVMFields carries the UDLM Machine.VM spec fields.
//
// The generated OpenAPI projection documents the exact shape. The DCM runtime
// validator enforces the pinned UDLM JSON Schema before processing requests.
type MachineVMFields map[string]interface{}
