//go:build linux

package oar

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"unsafe"

	"golang.org/x/sys/unix"
)

const (
	landlockFSFileRO   uint64 = unix.LANDLOCK_ACCESS_FS_READ_FILE
	landlockFSFileExec uint64 = unix.LANDLOCK_ACCESS_FS_READ_FILE | unix.LANDLOCK_ACCESS_FS_EXECUTE
	landlockFSFileRW   uint64 = unix.LANDLOCK_ACCESS_FS_READ_FILE | unix.LANDLOCK_ACCESS_FS_WRITE_FILE | unix.LANDLOCK_ACCESS_FS_EXECUTE

	landlockFSDirRO uint64 = unix.LANDLOCK_ACCESS_FS_READ_FILE |
		unix.LANDLOCK_ACCESS_FS_READ_DIR |
		unix.LANDLOCK_ACCESS_FS_EXECUTE

	landlockFSDirRWBase uint64 = unix.LANDLOCK_ACCESS_FS_EXECUTE |
		unix.LANDLOCK_ACCESS_FS_WRITE_FILE |
		unix.LANDLOCK_ACCESS_FS_READ_FILE |
		unix.LANDLOCK_ACCESS_FS_READ_DIR |
		unix.LANDLOCK_ACCESS_FS_REMOVE_DIR |
		unix.LANDLOCK_ACCESS_FS_REMOVE_FILE |
		unix.LANDLOCK_ACCESS_FS_MAKE_CHAR |
		unix.LANDLOCK_ACCESS_FS_MAKE_DIR |
		unix.LANDLOCK_ACCESS_FS_MAKE_REG |
		unix.LANDLOCK_ACCESS_FS_MAKE_SOCK |
		unix.LANDLOCK_ACCESS_FS_MAKE_FIFO |
		unix.LANDLOCK_ACCESS_FS_MAKE_BLOCK |
		unix.LANDLOCK_ACCESS_FS_MAKE_SYM

	landlockFileValidMask uint64 = unix.LANDLOCK_ACCESS_FS_EXECUTE |
		unix.LANDLOCK_ACCESS_FS_WRITE_FILE |
		unix.LANDLOCK_ACCESS_FS_READ_FILE |
		unix.LANDLOCK_ACCESS_FS_TRUNCATE
)

// standardReadOnlySystemPaths lists distro-standard read-only paths granted to
// Landlock-scoped OAR runners.
//
// "/proc/self" is deliberately omitted: opening "/proc/self" in transportd
// before exec resolves to /proc/<transportd_pid>, which would expose
// transportd's /proc/<pid>/cmdline (including --control-token) to the child
// process while failing to grant access to /proc/<child_pid>.
var standardReadOnlySystemPaths = []string{
	"/usr",
	"/lib",
	"/lib64",
	"/bin",
	"/sbin",
	"/etc",
	"/dev/urandom",
}

type landlockSyscallOps struct {
	createRuleset func(handledFS uint64) (int, error)
	addPathRule   func(rulesetFD int, path string, access uint64, handledFS uint64) error
	setNoNewPrivs func() error
	restrictSelf  func(rulesetFD int) error
	closeFD       func(fd int) error
}

func defaultLandlockOps() landlockSyscallOps {
	return landlockSyscallOps{
		createRuleset: func(handledFS uint64) (int, error) {
			attr := unix.LandlockRulesetAttr{Access_fs: handledFS}
			// Pass sizeof(Access_fs) = 8 bytes so the struct size is accepted by
			// all Linux Landlock ABI versions (v1 through v6+).
			r1, _, errno := unix.Syscall(
				unix.SYS_LANDLOCK_CREATE_RULESET,
				uintptr(unsafe.Pointer(&attr)),
				unsafe.Sizeof(attr.Access_fs),
				0,
			)
			if errno != 0 {
				return -1, errno
			}
			return int(r1), nil
		},
		addPathRule:   addLandlockPathRule,
		setNoNewPrivs: func() error { return unix.Prctl(unix.PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) },
		restrictSelf: func(rulesetFD int) error {
			_, _, errno := unix.Syscall(unix.SYS_LANDLOCK_RESTRICT_SELF, uintptr(rulesetFD), 0, 0)
			if errno != 0 {
				return errno
			}
			return nil
		},
		closeFD: unix.Close,
	}
}

// ProbeLandlock queries the running Linux kernel for Landlock ABI support via
// landlock_create_ruleset(NULL, 0, LANDLOCK_CREATE_RULESET_VERSION).
// In unprivileged or seccomp-restricted containers where Landlock is disabled
// or blocked, it safely returns Supported=false with the errno reason.
func ProbeLandlock() LandlockStatus {
	r1, _, errno := unix.Syscall(
		unix.SYS_LANDLOCK_CREATE_RULESET,
		0,
		0,
		unix.LANDLOCK_CREATE_RULESET_VERSION,
	)
	if errno != 0 {
		return LandlockStatus{
			Supported:  false,
			Applied:    false,
			ABIVersion: 0,
			Reason:     formatErrno(errno),
		}
	}
	return LandlockStatus{
		Supported:  true,
		Applied:    false,
		ABIVersion: int(r1),
		Reason:     "",
	}
}

// startCmdWithLandlock starts cmd, scoping the child via Linux Landlock when
// enabled and supported by the kernel.
//
// Callers must resolve cmd.Path and attach stdin/stdout/stderr descriptors
// before invoking startCmdWithLandlock. When Landlock is applied, the ruleset
// is restricted only on a dedicated runtime.LockOSThread goroutine that exits
// without calling runtime.UnlockOSThread so the Go runtime terminates that
// restricted OS thread instead of returning it to transportd's thread pool.
func startCmdWithLandlock(cmd *exec.Cmd, spec landlockSpec, enabled bool) (LandlockStatus, error) {
	probe := ProbeLandlock()
	if !enabled {
		probe.Reason = "disabled"
		return probe, cmd.Start()
	}
	if !probe.Supported {
		return probe, cmd.Start()
	}

	resolvedSpec := prepareLandlockSpec(spec, cmd.Path)

	type startResult struct {
		status LandlockStatus
		err    error
	}
	resCh := make(chan startResult, 1)

	go func() {
		// Lock to a fresh OS thread and deliberately omit runtime.UnlockOSThread:
		// exiting while locked instructs the Go runtime to destroy this OS thread
		// so Landlock restrictions never leak to unrelated daemon goroutines.
		runtime.LockOSThread()

		status := applyLandlockWithOps(probe.ABIVersion, resolvedSpec, defaultLandlockOps())
		err := cmd.Start()
		resCh <- startResult{status: status, err: err}
	}()

	res := <-resCh
	return res.status, res.err
}

func prepareLandlockSpec(spec landlockSpec, cmdPath string) landlockSpec {
	out := landlockSpec{
		rwDirs:    append([]string(nil), spec.rwDirs...),
		roFiles:   append([]string(nil), spec.roFiles...),
		execFiles: append([]string(nil), spec.execFiles...),
	}
	addUnique := func(dst *[]string, item string) {
		if item != "" && !slices.Contains(*dst, item) {
			*dst = append(*dst, item)
		}
	}

	addUnique(&out.rwDirs, "/tmp")
	if tmpDir := os.TempDir(); tmpDir != "" {
		addUnique(&out.rwDirs, tmpDir)
	}
	if cmdPath != "" {
		if abs, err := filepath.Abs(cmdPath); err == nil {
			addUnique(&out.execFiles, abs)
			if realPath, err := filepath.EvalSymlinks(abs); err == nil {
				addUnique(&out.execFiles, realPath)
			}
		}
	}
	return out
}

func applyLandlockWithOps(abiVersion int, spec landlockSpec, ops landlockSyscallOps) LandlockStatus {
	fail := func(reason string) LandlockStatus {
		return LandlockStatus{
			Supported:  true,
			Applied:    false,
			ABIVersion: abiVersion,
			Reason:     reason,
		}
	}

	handledFS, dirRW, fileRW := landlockAccessForABI(abiVersion)

	rulesetFD, err := ops.createRuleset(handledFS)
	if err != nil {
		return fail("landlock_create_ruleset: " + formatErr(err))
	}
	defer func() { _ = ops.closeFD(rulesetFD) }()

	ruleGroups := []struct {
		paths  []string
		access uint64
	}{
		// RW: workspace cwd, isolated per-thread session_dir, and /tmp.
		{paths: spec.rwDirs, access: dirRW},
		// RO: this tunnel's single 0600 token_file (never <runtime_dir>/tunnels/).
		{paths: spec.roFiles, access: landlockFSFileRO},
		// RO+Exec: resolved runner executable and its symlink target.
		{paths: spec.execFiles, access: landlockFSFileExec},
		// RO: distro-standard read-only system directories (excluding /proc/self).
		{paths: standardReadOnlySystemPaths, access: landlockFSDirRO},
		// RW: /dev/null for common stdout/stderr redirections.
		{paths: []string{"/dev/null"}, access: fileRW},
	}

	for _, group := range ruleGroups {
		for _, p := range group.paths {
			if p == "" {
				continue
			}
			if err := ops.addPathRule(rulesetFD, p, group.access, handledFS); err != nil {
				return fail(fmt.Sprintf("landlock_add_rule(%s): %s", p, formatErr(err)))
			}
		}
	}

	if err := ops.setNoNewPrivs(); err != nil {
		return fail("prctl(PR_SET_NO_NEW_PRIVS): " + formatErr(err))
	}

	if err := ops.restrictSelf(rulesetFD); err != nil {
		return fail("landlock_restrict_self: " + formatErr(err))
	}

	return LandlockStatus{
		Supported:  true,
		Applied:    true,
		ABIVersion: abiVersion,
		Reason:     "",
	}
}

// landlockAccessForABI computes filesystem access masks supported by abiVersion.
// Handled rights intentionally cap at ABI v3 filesystem rights (leaving
// Access_net unrestricted so runners can reach the loopback TCP proxy, and
// leaving IOCTL_DEV unrestricted so standard device ioctls continue working).
func landlockAccessForABI(abiVersion int) (handledFS, dirRW, fileRW uint64) {
	handledFS = landlockFSDirRWBase
	dirRW = landlockFSDirRWBase
	fileRW = landlockFSFileRW
	if abiVersion >= 2 {
		handledFS |= unix.LANDLOCK_ACCESS_FS_REFER
		dirRW |= unix.LANDLOCK_ACCESS_FS_REFER
	}
	if abiVersion >= 3 {
		handledFS |= unix.LANDLOCK_ACCESS_FS_TRUNCATE
		dirRW |= unix.LANDLOCK_ACCESS_FS_TRUNCATE
		fileRW |= unix.LANDLOCK_ACCESS_FS_TRUNCATE
	}
	return handledFS, dirRW, fileRW
}

func addLandlockPathRule(rulesetFD int, targetPath string, access, handledFS uint64) error {
	fd, err := unix.Open(targetPath, unix.O_PATH|unix.O_CLOEXEC, 0)
	if err != nil {
		// Gracefully skip optional system paths absent on a given Linux distro.
		if errors.Is(err, unix.ENOENT) || errors.Is(err, unix.ENOTDIR) {
			return nil
		}
		return err
	}
	defer func() { _ = unix.Close(fd) }()

	var st unix.Stat_t
	if err := unix.Fstat(fd, &st); err != nil {
		return err
	}

	allowed := access & handledFS
	if (st.Mode & unix.S_IFMT) != unix.S_IFDIR {
		// Linux Landlock returns EINVAL if directory-only access bits (READ_DIR,
		// MAKE_*, REMOVE_*, REFER) are applied to a non-directory file descriptor.
		allowed &= landlockFileValidMask
	}
	if allowed == 0 {
		return nil
	}

	pathAttr := unix.LandlockPathBeneathAttr{
		Allowed_access: allowed,
		Parent_fd:      int32(fd),
	}
	_, _, errno := unix.Syscall6(
		unix.SYS_LANDLOCK_ADD_RULE,
		uintptr(rulesetFD),
		uintptr(unix.LANDLOCK_RULE_PATH_BENEATH),
		uintptr(unsafe.Pointer(&pathAttr)),
		0,
		0,
		0,
	)
	if errno != 0 {
		return errno
	}
	return nil
}

func formatErrno(errno unix.Errno) string {
	// On Linux EOPNOTSUPP and ENOTSUP share errno 95; prefer EOPNOTSUPP to
	// match Linux Landlock kernel documentation.
	if errno == unix.EOPNOTSUPP {
		return fmt.Sprintf("EOPNOTSUPP: %s", errno.Error())
	}
	if name := unix.ErrnoName(errno); name != "" {
		return fmt.Sprintf("%s: %s", name, errno.Error())
	}
	return errno.Error()
}

func formatErr(err error) string {
	var errno unix.Errno
	if errors.As(err, &errno) {
		return formatErrno(errno)
	}
	return err.Error()
}
