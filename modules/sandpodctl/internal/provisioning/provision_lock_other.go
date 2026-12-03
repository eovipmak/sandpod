//go:build !linux

package provisioning

import "os"

func ownedProvisionFile(os.FileInfo) bool { return false }

func lockProvisionFile(string) (*os.File, error) {
	return nil, provisionConflict("keyed provisioning requires Linux")
}
