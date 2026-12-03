//go:build linux

package provisioning

import (
	"bytes"
	"errors"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"strings"
	"testing"
)

const firstOperationKey = "0123456789abcdef0123456789abcdef"
const otherOperationKey = "fedcba9876543210fedcba9876543210"

func fixtureIdentity() provisionIdentity {
	return provisionIdentity{Instance: "231", User: "svc-resume-fixture", Web: "18181", SSH: "18282",
		Image: "localhost/sandpod/customer-runtime:node-shared", CPUs: "1.0", Memory: "1g", IOWeight: "100", Quota: "10"}
}

func openFixtureState(t *testing.T, path string) *provisionState {
	t.Helper()
	state, err := openProvisionState(path, true)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(state.close)
	return state
}

func requireProvisionConflict(t *testing.T, err error) {
	t.Helper()
	var conflict provisionConflict
	if !errors.As(err, &conflict) {
		t.Fatalf("expected a provisioning conflict, got %v", err)
	}
}

func TestProvisionJournalKeepsIdentityReservedAcrossRestart(t *testing.T) {
	registry := filepath.Join(t.TempDir(), "customers.tsv")
	state := openFixtureState(t, registry)
	desired := fixtureIdentity()
	if err := state.save(firstOperationKey, provisionClaim{Identity: desired, UID: "1234"}); err != nil {
		t.Fatal(err)
	}
	state.close()

	reopened := openFixtureState(t, registry)
	claim, err := reopened.load(firstOperationKey)
	if err != nil || claim.Identity != desired || claim.UID != "1234" || claim.Complete {
		t.Fatalf("persisted claim mismatch: %+v, %v", claim, err)
	}
	if err := reopened.checkClaims(firstOperationKey, desired); err != nil {
		t.Fatalf("operation could not reacquire its own reservation: %v", err)
	}
	other := desired
	other.Instance, other.User, other.Web, other.SSH = "232", "svc-resume-other", "19191", desired.Web
	requireProvisionConflict(t, reopened.checkClaims(otherOperationKey, other))
	legacy := desired
	legacy.Web, legacy.SSH = "19191", "19292"
	requireProvisionConflict(t, reopened.checkClaims("", legacy))
}

func TestProvisionRegistryAppendIsIdempotentAndNeverOverwritesAConflict(t *testing.T) {
	registry := filepath.Join(t.TempDir(), "customers.tsv")
	state := openFixtureState(t, registry)
	desired := fixtureIdentity()
	old := "# first line\n003\tsvc-c003\tcustomer-003\t18003\t19003\tlocalhost/old"
	if err := os.WriteFile(registry, []byte(old), 0640); err != nil {
		t.Fatal(err)
	}
	if err := state.register(desired); err != nil {
		t.Fatal(err)
	}
	if err := state.register(desired); err != nil {
		t.Fatal(err)
	}
	conflict := desired
	conflict.SSH = "19999"
	requireProvisionConflict(t, state.register(conflict))
	data, err := os.ReadFile(registry)
	if err != nil {
		t.Fatal(err)
	}
	if want := old + "\n" + desired.registryRow() + "\n"; string(data) != want {
		t.Fatalf("registry data = %q, want %q", data, want)
	}
}

func TestProvisionLockRemainsHeldBySurvivingChild(t *testing.T) {
	registry := filepath.Join(t.TempDir(), "customers.tsv")
	state := openFixtureState(t, registry)
	stdin, writer, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer stdin.Close()
	defer writer.Close()
	child := state.inherit(exec.Command("sh", "-c", "read -r ignored"))
	child.Stdin = stdin
	if err := child.Start(); err != nil {
		t.Fatal(err)
	}
	defer child.Wait()
	state.close()

	other, lockErr := openProvisionState(registry, true)
	if other != nil {
		other.close()
	}
	if _, err := writer.WriteString("release\n"); err != nil {
		t.Fatal(err)
	}
	if lockErr == nil {
		t.Fatal("a controller acquired the journal lock while the old child was still running")
	}
	if err := child.Wait(); err != nil {
		t.Fatal(err)
	}
	openFixtureState(t, registry)
}

func TestProvisionAccountCanBeAdoptedOnlyWithTheSameRootStamp(t *testing.T) {
	account := &user.User{Uid: "1234", HomeDir: "/home/svc-fixture", Name: operationAccountMarker(firstOperationKey)}
	if !ownedProvisionAccount(account, firstOperationKey, "") {
		t.Fatal("a crash immediately after useradd must allow the stamped account to resume")
	}
	if !ownedProvisionAccount(account, firstOperationKey, "1234") {
		t.Fatal("a provisioned account with a matching persisted UID was rejected")
	}
	if ownedProvisionAccount(account, otherOperationKey, "") || ownedProvisionAccount(account, firstOperationKey, "1235") {
		t.Fatal("different ownership proof was accepted")
	}
	account.Uid = "0"
	if ownedProvisionAccount(account, firstOperationKey, "") {
		t.Fatal("root account was accepted")
	}
}

func TestKeyedPortMappingsUseActualOwnedLoopbackPorts(t *testing.T) {
	ports := "22/tcp -> 127.0.0.1:18282\n80/tcp -> 127.0.0.1:18181\n"
	if err := verifyKeyedPortMappings(ports, "18181", "18282"); err != nil {
		t.Fatal(err)
	}
	for _, wrong := range []string{strings.Replace(ports, "127.0.0.1", "0.0.0.0", 1),
		strings.Replace(ports, "18181", "18182", 1), "22/tcp -> 127.0.0.1:18282\n", ports + "22/tcp -> 127.0.0.1:18282\n"} {
		requireProvisionConflict(t, verifyKeyedPortMappings(wrong, "18181", "18282"))
	}
}

func TestKeyedContainerMustMatchOperationAndImage(t *testing.T) {
	if err := verifyKeyedContainer("true\nkey-one\naabbcc\n", "key-one", "sha256:aabbcc\n"); err != nil {
		t.Fatal(err)
	}
	requireProvisionConflict(t, verifyKeyedContainer("true\nkey-two\naabbcc\n", "key-one", "aabbcc"))
	requireProvisionConflict(t, verifyKeyedContainer("true\nkey-one\n112233\n", "key-one", "aabbcc"))
}

func TestKeyedManagedFileRetainsExistingDataAndRejectsConfigurationDrift(t *testing.T) {
	file := filepath.Join(t.TempDir(), "10-instance.conf")
	install := func(data, keep string) error {
		cmd := exec.Command("sh", "-c", installManagedFile, "fixture", file, keep)
		cmd.Stdin = bytes.NewBufferString(data)
		return checkedCustomerCommand(cmd, "different customer state")
	}
	if err := install("pinned", "no"); err != nil {
		t.Fatal(err)
	}
	if err := install("pinned", "no"); err != nil {
		t.Fatal(err)
	}
	requireProvisionConflict(t, install("drift", "no"))
	if err := install("updated-default", "yes"); err != nil {
		t.Fatal(err)
	}
	if data, err := os.ReadFile(file); err != nil || string(data) != "pinned" {
		t.Fatalf("existing data changed: %q, %v", data, err)
	}
}
