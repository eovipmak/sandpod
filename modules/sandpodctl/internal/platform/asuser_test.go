package platform

import (
	"reflect"
	"testing"
)

func TestAsUserArgs(t *testing.T) {
	t.Setenv("SANDPOD_HOST_USER_MOUNT", "")
	c := AsUser("svc-c001", "/home/svc-c001", 1234, "podman", "exec", "customer-001")
	want := []string{"runuser", "-u", "svc-c001", "--", "env",
		"HOME=/home/svc-c001",
		"XDG_RUNTIME_DIR=/run/user/1234",
		"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1234/bus",
		"podman", "exec", "customer-001"}
	if !reflect.DeepEqual(c.Args, want) {
		t.Fatalf("AsUser args = %v\nwant %v", c.Args, want)
	}
	// runuser keeps the caller's cwd; AsUser must pin it to the account home
	// so callers running from root's home don't fail with "cannot chdir".
	if c.Dir != "/home/svc-c001" {
		t.Fatalf("AsUser Dir = %q, want /home/svc-c001", c.Dir)
	}
}

func TestAsUserHostMountNamespacePreservesAccountAndWorkingDirectory(t *testing.T) {
	t.Setenv("SANDPOD_HOST_USER_MOUNT", "1")
	home := "/home/svc-c001"
	c := AsUser("svc-c001", home, 1234, "systemctl", "--user", "start", "customer@001.service")
	want := []string{"/usr/bin/nsenter", "--mount=/proc/1/ns/mnt", "--wd=" + home, "--", "/usr/sbin/runuser",
		"-u", "svc-c001", "--", "env", "HOME=" + home, "XDG_RUNTIME_DIR=/run/user/1234",
		"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1234/bus", "systemctl", "--user", "start", "customer@001.service"}
	if !reflect.DeepEqual(c.Args, want) || c.Dir != home {
		t.Fatalf("AsUser host namespace args = %v, working directory = %q", c.Args, c.Dir)
	}
	if cmd := AsUser("root", "/root", 0, "id"); cmd.Args[0] != "runuser" {
		t.Fatalf("root command must not enter the host mount namespace: %v", cmd.Args)
	}
}
