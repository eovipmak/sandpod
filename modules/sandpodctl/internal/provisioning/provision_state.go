package provisioning

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
)

var validOperationKey = regexp.MustCompile(`^[0-9a-f]{32}$`)

type provisionConflict string

func (e provisionConflict) Error() string { return string(e) }

func provisionError(err error) int {
	fmt.Fprintln(os.Stderr, err)
	var conflict provisionConflict
	if errors.As(err, &conflict) {
		return 2
	}
	return 1
}

func validKeyedPort(value string) bool {
	port, err := strconv.Atoi(value)
	return err == nil && port > 0 && port <= 65535 && value == strconv.Itoa(port)
}

type provisionIdentity struct {
	Instance, User, Web, SSH, Image string
	CPUs, Memory, IOWeight, Quota   string
	HardInodes, SoftInodes          string
}

func (p provisionIdentity) registryRow() string {
	return strings.Join([]string{p.Instance, p.User, "customer-" + p.Instance, p.Web, p.SSH, p.Image}, "\t")
}

type provisionClaim struct {
	Identity provisionIdentity
	UID      string
	Complete bool
}

type provisionState struct {
	registry string
	dir      string
	lock     *os.File
}

func openProvisionState(registry string, keyed bool) (*provisionState, error) {
	if runtime.GOOS != "linux" {
		if keyed {
			return nil, provisionConflict("keyed provisioning requires Linux")
		}
		return nil, nil
	}
	path, err := filepath.Abs(registry)
	if err != nil {
		return nil, err
	}
	parent := filepath.Dir(path)
	if err := os.MkdirAll(parent, 0755); err != nil {
		return nil, err
	}
	parent, err = filepath.EvalSymlinks(parent)
	if err != nil {
		return nil, err
	}
	info, err := os.Stat(parent)
	if err != nil {
		return nil, err
	}
	if !ownedProvisionFile(info) || info.Mode().Perm()&0022 != 0 {
		if !keyed {
			return nil, nil
		}
		return nil, provisionConflict("keyed provisioning requires a protected registry directory")
	}
	state := &provisionState{registry: filepath.Join(parent, filepath.Base(path))}
	state.dir = state.registry + ".provision-operations"
	if err := os.Mkdir(state.dir, 0700); err != nil && !errors.Is(err, os.ErrExist) {
		return nil, err
	}
	info, err = os.Lstat(state.dir)
	if err != nil {
		return nil, err
	}
	if !info.IsDir() || !ownedProvisionFile(info) || info.Mode().Perm() != 0700 {
		return nil, provisionConflict("unsafe provision journal directory")
	}
	if err := syncProvisionDir(parent); err != nil {
		return nil, err
	}
	state.lock, err = lockProvisionFile(filepath.Join(state.dir, "lock"))
	if err != nil {
		return nil, err
	}
	return state, nil
}

func (s *provisionState) close() { _ = s.lock.Close() }

func (s *provisionState) inherit(cmd *exec.Cmd) *exec.Cmd {
	if s != nil {
		cmd.ExtraFiles = append(cmd.ExtraFiles, s.lock)
	}
	return cmd
}

func (s *provisionState) load(key string) (provisionClaim, error) {
	var claim provisionClaim
	path := filepath.Join(s.dir, key+".json")
	data, err := os.ReadFile(path)
	if err == nil {
		err = json.Unmarshal(data, &claim)
		if err == nil && (claim.Identity.Instance == "" || claim.Identity.User == "") {
			err = fmt.Errorf("invalid provision journal entry")
		}
	}
	return claim, err
}

func (s *provisionState) save(key string, claim provisionClaim) error {
	data, err := json.Marshal(claim)
	if err != nil {
		return err
	}
	return durableProvisionWrite(filepath.Join(s.dir, key+".json"), data, 0600)
}

func syncProvisionDir(path string) error {
	dir, err := os.Open(path)
	if err != nil {
		return err
	}
	defer dir.Close()
	return dir.Sync()
}

func durableProvisionWrite(path string, data []byte, mode os.FileMode) error {
	file, err := os.CreateTemp(filepath.Dir(path), ".provision-*")
	if err != nil {
		return err
	}
	defer os.Remove(file.Name())
	defer file.Close()
	if _, err := file.Write(data); err != nil {
		return err
	}
	if err := file.Chmod(mode); err != nil {
		return err
	}
	if err := file.Sync(); err != nil {
		return err
	}
	if err := file.Close(); err != nil {
		return err
	}
	if err := os.Rename(file.Name(), path); err != nil {
		return err
	}
	return syncProvisionDir(filepath.Dir(path))
}

func (s *provisionState) readRegistry() ([]byte, error) {
	info, err := os.Lstat(s.registry)
	if errors.Is(err, os.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() || !ownedProvisionFile(info) || info.Mode().Perm()&0022 != 0 {
		return nil, provisionConflict("unsafe customer registry file")
	}
	return os.ReadFile(s.registry)
}

func registryAllocation(raw []byte, desired provisionIdentity, allowExact bool) (bool, error) {
	found := false
	for _, line := range strings.Split(string(raw), "\n") {
		line = strings.TrimSuffix(line, "\r")
		if strings.TrimSpace(line) == "" || strings.HasPrefix(strings.TrimSpace(line), "#") {
			continue
		}
		fields := strings.Split(line, "\t")
		if len(fields) < 6 {
			return false, fmt.Errorf("invalid customer registry row")
		}
		if allowExact && line == desired.registryRow() && !found {
			found = true
			continue
		}
		if fields[0] == desired.Instance || fields[1] == desired.User || fields[2] == "customer-"+desired.Instance ||
			fields[3] == desired.Web || fields[3] == desired.SSH || fields[4] == desired.Web || fields[4] == desired.SSH {
			return false, provisionConflict("customer identity or port already belongs to another allocation")
		}
	}
	return found, nil
}

func (s *provisionState) checkClaims(key string, desired provisionIdentity) error {
	entries, err := os.ReadDir(s.dir)
	if err != nil {
		return err
	}
	for _, entry := range entries {
		otherKey := strings.TrimSuffix(entry.Name(), ".json")
		if otherKey == key || !validOperationKey.MatchString(otherKey) || otherKey == entry.Name() {
			continue
		}
		other, err := s.load(otherKey)
		if err != nil {
			return err
		}
		p := other.Identity
		if p.Instance != desired.Instance && p.User != desired.User && p.Web != desired.Web && p.Web != desired.SSH && p.SSH != desired.Web && p.SSH != desired.SSH {
			continue
		}
		if other.Complete {
			// An explicitly removed customer can release its identity. Its old key
			// still exists so that a stale replay can never create it again.
			raw, err := s.readRegistry()
			if err != nil {
				return err
			}
			registered, err := registryAllocation(raw, p, true)
			if err == nil && !registered {
				_, err = user.Lookup(p.User)
				var absent user.UnknownUserError
				if errors.As(err, &absent) {
					continue
				}
			}
		}
		return provisionConflict("customer identity or port is reserved by another provisioning operation")
	}
	return nil
}
