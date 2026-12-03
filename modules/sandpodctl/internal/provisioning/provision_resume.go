package provisioning

import (
	"bytes"
	"errors"
	"fmt"
	"net"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"strconv"
	"strings"

	"sandpodctl/internal/platform"
	"sandpodctl/internal/storage"
)

type provisionAssets struct {
	Template, Nginx, Index, Pilot string
	ImageTar, ImageSourceUser     string
	SkipTransfer                  bool
	CPUPercent                    int
	MemoryHigh                    int64
	MemorySystemd                 string
}

func operationAccountMarker(key string) string { return "sandpod-op-" + key }

func ownedProvisionAccount(account *user.User, key, uid string) bool {
	if account == nil || account.HomeDir == "" || !filepath.IsAbs(account.HomeDir) || account.HomeDir == "/" ||
		account.Name != operationAccountMarker(key) || (uid != "" && uid != account.Uid) {
		return false
	}
	value, err := strconv.Atoi(account.Uid)
	return err == nil && value > 0
}

func lookUpProvisionAccount(name string) (*user.User, error) {
	account, err := user.Lookup(name)
	var absent user.UnknownUserError
	if errors.As(err, &absent) {
		return nil, nil
	}
	return account, err
}

func runKeyedProvision(key, registry string, desired provisionIdentity, assets provisionAssets) int {
	state, err := openProvisionState(registry, true)
	if err != nil {
		return provisionError(err)
	}
	defer state.close()
	if err := state.reconcile(key, desired, assets); err != nil {
		return provisionError(err)
	}
	fmt.Printf("Provisioned customer %s with operation %s\n", desired.Instance, key)
	return 0
}

func (s *provisionState) reconcile(key string, desired provisionIdentity, assets provisionAssets) error {
	claim, err := s.load(key)
	newClaim := errors.Is(err, os.ErrNotExist)
	if err != nil && !newClaim {
		return err
	}
	if !newClaim && claim.Identity != desired {
		return provisionConflict("provision operation key is already bound to another request")
	}
	if err := s.checkClaims(key, desired); err != nil {
		return err
	}
	raw, err := s.readRegistry()
	if err != nil {
		return err
	}
	registered, err := registryAllocation(raw, desired, !newClaim)
	if err != nil {
		return err
	}
	account, err := lookUpProvisionAccount(desired.User)
	if err != nil {
		return err
	}
	if newClaim {
		if account != nil {
			return provisionConflict("service account already exists without this provisioning operation")
		}
		if keyedPortInUse(desired.Web) || keyedPortInUse(desired.SSH) {
			return provisionConflict("requested customer port is already in use")
		}
		claim = provisionClaim{Identity: desired}
		if err := s.save(key, claim); err != nil {
			return err
		}
	}
	if claim.Complete {
		if !registered || !ownedProvisionAccount(account, key, claim.UID) {
			return provisionConflict("completed provisioning allocation is no longer present")
		}
		return nil
	}
	if account == nil {
		if claim.UID != "" || registered {
			return provisionConflict("provisioning service account was removed")
		}
		// Stamping GECOS in useradd's own account transaction closes the gap
		// between successful account creation and a durable CLI checkpoint.
		if err := platform.RunCmd(s.inherit(exec.Command("useradd", "--create-home", "--shell", "/sbin/nologin",
			"--comment", operationAccountMarker(key), desired.User))); err != nil {
			return fmt.Errorf("create service account: %w", err)
		}
		account, err = lookUpProvisionAccount(desired.User)
		if err != nil || account == nil {
			return fmt.Errorf("created service account cannot be resolved")
		}
	}
	if !ownedProvisionAccount(account, key, claim.UID) {
		return provisionConflict("service account ownership changed during provisioning")
	}
	if claim.UID == "" {
		claim.UID = account.Uid
		if err := s.save(key, claim); err != nil {
			return err
		}
	}
	uid, _ := strconv.Atoi(account.Uid)
	customer := keyedCustomer{state: s, desired: desired, key: key, home: account.HomeDir, uid: uid}
	if err := customer.prepare(assets); err != nil {
		return err
	}
	if err := customer.start(assets, raw); err != nil {
		return err
	}
	if err := customer.userCommand("sync", "-f", "."); err != nil {
		return err
	}
	if err := s.register(desired); err != nil {
		return err
	}

	qgb, _ := strconv.Atoi(desired.Quota)
	softGB := max(qgb*8/10, 1)
	quota := []string{desired.User, "--hard-gb", desired.Quota, "--soft-gb", strconv.Itoa(softGB)}
	if hi, _ := strconv.Atoi(desired.HardInodes); hi > 0 {
		quota = append(quota, "--hard-inodes", desired.HardInodes)
	}
	if si, _ := strconv.Atoi(desired.SoftInodes); si > 0 {
		quota = append(quota, "--soft-inodes", desired.SoftInodes)
	}
	if storage.SetCustomerQuota(quota) != 0 {
		fmt.Fprintln(os.Stderr, "NOTE: quota not enforced yet (see host-storage README).")
	}
	claim.Complete = true
	return s.save(key, claim)
}

func (s *provisionState) register(desired provisionIdentity) error {
	return withRegistryLock(s.registry, func() error {
		raw, err := s.readRegistry()
		if err != nil {
			return err
		}
		registered, err := registryAllocation(raw, desired, true)
		if err != nil || registered {
			return err
		}
		if len(raw) == 0 {
			raw = []byte("#instance\tservice_user\tcontainer\tweb_port\tssh_port\timage\n")
		} else if raw[len(raw)-1] != '\n' {
			raw = append(raw, '\n')
		}
		raw = append(raw, desired.registryRow()+"\n"...)
		return durableProvisionWrite(s.registry, raw, 0644)
	})
}

type keyedCustomer struct {
	state   *provisionState
	desired provisionIdentity
	key     string
	home    string
	uid     int
}

const provisionContainerLabel = "io.sandpod.provision-operation"

func (c keyedCustomer) asUser(name string, args ...string) *exec.Cmd {
	return c.state.inherit(platform.AsUser(c.desired.User, c.home, c.uid, name, args...))
}

func (c keyedCustomer) userCommand(name string, args ...string) error {
	return platform.RunCmd(c.asUser(name, args...))
}

// Managed files are always written as the service account, including on
// retry. This keeps a user-controlled symlink from redirecting a root write.
// Atomic replacement of a missing file avoids recording a partially written
// Quadlet after a controller crash. Fixed per-instance configuration must
// remain byte-identical on replay; shared templates and tenant data are kept.
const installManagedFile = `
set -eu
target=$1
keep=$2
if [ -L "$target" ]; then exit 73; fi
if [ -e "$target" ]; then
    [ -f "$target" ] || exit 73
    [ "$keep" = yes ] && exit 0
    cmp -s -- "$target" - && exit 0
    exit 73
fi
tmp=$(mktemp -- "$(dirname -- "$target")/.sandpod-XXXXXX")
trap 'rm -f -- "$tmp"' EXIT
cat > "$tmp"
chmod 0644 "$tmp"
mv --no-clobber --no-target-directory -- "$tmp" "$target"
[ -e "$tmp" ] && exit 73
exit 0
`

func (c keyedCustomer) install(target string, data []byte, keep string) error {
	cmd := c.asUser("sh", "-c", installManagedFile, "sandpod-file", target, keep)
	cmd.Stdin = bytes.NewReader(data)
	return checkedCustomerCommand(cmd, "customer configuration changed during provisioning")
}

func checkedCustomerCommand(cmd *exec.Cmd, conflict string) error {
	err := cmd.Run()
	var exit *exec.ExitError
	if errors.As(err, &exit) && exit.ExitCode() == 73 {
		return provisionConflict(conflict)
	}
	return err
}

func (c keyedCustomer) prepare(assets provisionAssets) error {
	p := c.desired
	base := ".config/containers/systemd/"
	unit := base + "customer@" + p.Instance + ".container"
	drop := unit + ".d/"
	if err := c.userCommand("mkdir", "-p", "--", drop, "data/public_html", "config/sites", "config/supervisor"); err != nil {
		return err
	}
	for _, item := range []struct{ source, target string }{
		{assets.Template, base + "customer@.container"}, {assets.Nginx, "config/nginx.conf"},
		{assets.Index, "data/public_html/index.html"}, {assets.Pilot, "data/public_html/index.php"},
	} {
		data, err := os.ReadFile(item.source)
		if err != nil {
			return err
		}
		if err := c.install(item.target, data, "yes"); err != nil {
			return err
		}
	}
	inst := fmt.Sprintf("[Container]\nImage=%s\nLabel=%s=%s\nPublishPort=127.0.0.1:%s:80\nPublishPort=127.0.0.1:%s:22\n",
		p.Image, provisionContainerLabel, c.key, p.Web, p.SSH)
	resources := fmt.Sprintf(`[Container]
Memory=%s
PidsLimit=512
PodmanArgs=--memory-swap=%s --cpus=%s

[Service]
CPUQuota=%d%%
CPUWeight=100
MemoryHigh=%d
MemoryMax=%s
MemorySwapMax=0
TasksMax=1024
IOWeight=%s
`, p.Memory, p.Memory, p.CPUs, assets.CPUPercent, assets.MemoryHigh, assets.MemorySystemd, p.IOWeight)
	if err := c.install(drop+"10-instance.conf", []byte(inst), "no"); err != nil {
		return err
	}
	if err := c.install(drop+"20-resources.conf", []byte(resources), "no"); err != nil {
		return err
	}
	cmd := c.asUser("sh", "-c", `
set -eu
if [ -L "$1" ]; then [ "$(readlink -- "$1")" = customer@.container ] || exit 73
elif [ -e "$1" ]; then exit 73
else ln -sT -- customer@.container "$1"
fi`, "sandpod-unit", unit)
	return checkedCustomerCommand(cmd, "customer systemd unit changed during provisioning")
}

func (c keyedCustomer) start(assets provisionAssets, rawRegistry []byte) error {
	p := c.desired
	unit := "customer@" + p.Instance + ".service"
	if err := platform.RunCmd(c.state.inherit(exec.Command("loginctl", "enable-linger", p.User))); err != nil {
		return fmt.Errorf("enable customer user manager: %w", err)
	}
	if c.asUser("systemctl", "--user", "is-active", "--quiet", unit).Run() == nil {
		return c.verifyPorts()
	}
	if keyedPortInUse(p.Web) || keyedPortInUse(p.SSH) {
		return fmt.Errorf("requested customer port is busy before the owned service is active")
	}
	if !assets.SkipTransfer && !imageExistsAs(p.User, c.home, c.uid, p.Image) {
		if err := c.loadImage(assets, rawRegistry); err != nil {
			return err
		}
	}
	if err := c.userCommand("systemctl", "--user", "daemon-reload"); err != nil {
		return err
	}
	if err := c.userCommand("systemctl", "--user", "start", unit); err != nil {
		return err
	}
	return c.verifyPorts()
}

func keyedPortInUse(port string) bool {
	if portInUse(port) {
		return true
	}
	listener, err := net.Listen("tcp4", "127.0.0.1:"+port)
	if err != nil {
		return true
	}
	_ = listener.Close()
	return false
}

func (c keyedCustomer) loadImage(assets provisionAssets, rawRegistry []byte) error {
	if assets.ImageTar != "" {
		return c.userCommand("podman", "load", "-i", assets.ImageTar)
	}
	donors := []string{assets.ImageSourceUser}
	for _, line := range strings.Split(string(rawRegistry), "\n") {
		fields := strings.Split(line, "\t")
		if !strings.HasPrefix(strings.TrimSpace(line), "#") && len(fields) >= 6 && platform.ValidServiceUser(fields[1]) {
			donors = append(donors, fields[1])
		}
	}
	donors = append(donors, "svc-c001")
	seen := map[string]bool{"": true, c.desired.User: true}
	for _, donor := range donors {
		if seen[donor] {
			continue
		}
		seen[donor] = true
		home, uid, err := platform.LookupAccount(donor)
		if err != nil || !imageExistsAs(donor, home, uid, c.desired.Image) {
			continue
		}
		save := c.state.inherit(platform.AsUser(donor, home, uid, "podman", "save", c.desired.Image))
		load := c.asUser("podman", "load")
		if err := transferKeyedImage(save, load); err == nil {
			return nil
		}
	}
	// Without a local copy, Quadlet can pull the requested image itself.
	return nil
}

func transferKeyedImage(save, load *exec.Cmd) error {
	reader, writer, err := os.Pipe()
	if err != nil {
		return err
	}
	defer reader.Close()
	defer writer.Close()
	save.Stdout, save.Stderr = writer, os.Stderr
	load.Stdin, load.Stdout, load.Stderr = reader, os.Stdout, os.Stderr
	if err := load.Start(); err != nil {
		return err
	}
	_ = reader.Close()
	if err := save.Start(); err != nil {
		_ = writer.Close()
		_ = load.Wait()
		return err
	}
	_ = writer.Close()
	return errors.Join(save.Wait(), load.Wait())
}

func (c keyedCustomer) verifyPorts() error {
	p := c.desired
	container := "customer-" + p.Instance
	format := "{{.State.Running}}\n{{index .Config.Labels \"" + provisionContainerLabel + "\"}}\n{{.Image}}"
	state, err := c.asUser("podman", "container", "inspect", "--format", format, container).Output()
	if err != nil {
		return fmt.Errorf("customer container is not running")
	}
	image, err := c.asUser("podman", "image", "inspect", "--format", "{{.Id}}", p.Image).Output()
	if err != nil {
		return fmt.Errorf("resolve the requested customer image: %w", err)
	}
	if err := verifyKeyedContainer(string(state), c.key, string(image)); err != nil {
		return err
	}
	output, err := c.asUser("podman", "port", container).Output()
	if err != nil {
		return err
	}
	return verifyKeyedPortMappings(string(output), p.Web, p.SSH)
}

func verifyKeyedContainer(state, key, image string) error {
	fields := strings.Split(strings.TrimSpace(state), "\n")
	if len(fields) != 3 || fields[0] != "true" {
		return fmt.Errorf("customer container is not running or has invalid inspect data")
	}
	want := strings.TrimPrefix(strings.TrimSpace(image), "sha256:")
	if fields[1] != key || want == "" || strings.TrimPrefix(fields[2], "sha256:") != want {
		return provisionConflict("active container belongs to a different operation or image")
	}
	return nil
}

func verifyKeyedPortMappings(output, web, ssh string) error {
	expected := map[string]string{"80/tcp": "127.0.0.1:" + web, "22/tcp": "127.0.0.1:" + ssh}
	for _, line := range strings.Split(strings.TrimSpace(output), "\n") {
		fields := strings.Fields(line)
		if len(fields) != 3 || fields[1] != "->" || expected[fields[0]] != fields[2] {
			return provisionConflict("active customer has unexpected port mappings")
		}
		delete(expected, fields[0])
	}
	if len(expected) != 0 {
		return provisionConflict("active customer is missing a reserved port mapping")
	}
	return nil
}
