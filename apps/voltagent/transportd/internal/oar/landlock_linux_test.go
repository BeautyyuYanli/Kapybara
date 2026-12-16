//go:build linux

package oar

import (
	"strings"
	"testing"

	"golang.org/x/sys/unix"
)

func TestApplyLandlockABIBitmasksRulesAndNoProcSelf(t *testing.T) {
	spec := landlockSpec{
		rwDirs:    []string{"/workspace", "/var/lib/voltagent/harness-sessions/thr_1", "/tmp"},
		roFiles:   []string{"/run/voltagent-transportd/tunnels/abc/token"},
		execFiles: []string{"/usr/local/bin/voltagent-oar-runner"},
	}

	abiCases := []struct {
		name          string
		abi           int
		wantHandledFS uint64
		wantDirRW     uint64
		wantDevNullRW uint64
	}{
		{
			name:          "abi_v1",
			abi:           1,
			wantHandledFS: landlockFSDirRWBase,
			wantDirRW:     landlockFSDirRWBase,
			wantDevNullRW: landlockFSFileRW,
		},
		{
			name:          "abi_v2_adds_refer",
			abi:           2,
			wantHandledFS: landlockFSDirRWBase | unix.LANDLOCK_ACCESS_FS_REFER,
			wantDirRW:     landlockFSDirRWBase | unix.LANDLOCK_ACCESS_FS_REFER,
			wantDevNullRW: landlockFSFileRW,
		},
		{
			name:          "abi_v3_adds_refer_and_truncate",
			abi:           3,
			wantHandledFS: landlockFSDirRWBase | unix.LANDLOCK_ACCESS_FS_REFER | unix.LANDLOCK_ACCESS_FS_TRUNCATE,
			wantDirRW:     landlockFSDirRWBase | unix.LANDLOCK_ACCESS_FS_REFER | unix.LANDLOCK_ACCESS_FS_TRUNCATE,
			wantDevNullRW: landlockFSFileRW | unix.LANDLOCK_ACCESS_FS_TRUNCATE,
		},
		{
			name:          "abi_v5_caps_at_v3_fs_rights",
			abi:           5,
			wantHandledFS: landlockFSDirRWBase | unix.LANDLOCK_ACCESS_FS_REFER | unix.LANDLOCK_ACCESS_FS_TRUNCATE,
			wantDirRW:     landlockFSDirRWBase | unix.LANDLOCK_ACCESS_FS_REFER | unix.LANDLOCK_ACCESS_FS_TRUNCATE,
			wantDevNullRW: landlockFSFileRW | unix.LANDLOCK_ACCESS_FS_TRUNCATE,
		},
	}

	for _, tc := range abiCases {
		t.Run(tc.name, func(t *testing.T) {
			var gotHandled uint64
			rules := make(map[string]uint64)
			closedFD := -1

			ops := landlockSyscallOps{
				createRuleset: func(handledFS uint64) (int, error) {
					gotHandled = handledFS
					return 77, nil
				},
				addPathRule: func(rulesetFD int, p string, access uint64, handledFS uint64) error {
					if rulesetFD != 77 {
						t.Errorf("unexpected rulesetFD=%d", rulesetFD)
					}
					if handledFS != tc.wantHandledFS {
						t.Errorf("addPathRule(%s) handledFS=%#x want %#x", p, handledFS, tc.wantHandledFS)
					}
					rules[p] = access
					return nil
				},
				setNoNewPrivs: func() error { return nil },
				restrictSelf: func(rulesetFD int) error {
					if rulesetFD != 77 {
						t.Errorf("restrictSelf unexpected rulesetFD=%d", rulesetFD)
					}
					return nil
				},
				closeFD: func(fd int) error {
					closedFD = fd
					return nil
				},
			}

			st := applyLandlockWithOps(tc.abi, spec, ops)
			if !st.Supported || !st.Applied || st.ABIVersion != tc.abi || st.Reason != "" {
				t.Fatalf("expected Applied=true ABI=%d, got %+v", tc.abi, st)
			}
			if gotHandled != tc.wantHandledFS {
				t.Fatalf("handledFS=%#x want %#x", gotHandled, tc.wantHandledFS)
			}
			if closedFD != 77 {
				t.Fatalf("expected closeFD(77) called, got %d", closedFD)
			}
			// /proc/self must NEVER be pre-opened in transportd's Landlock ruleset.
			if _, leaked := rules["/proc/self"]; leaked {
				t.Fatal("/proc/self must not be present in Landlock ruleset")
			}
			if rules["/workspace"] != tc.wantDirRW {
				t.Fatalf("workspace access=%#x want %#x", rules["/workspace"], tc.wantDirRW)
			}
			if rules["/run/voltagent-transportd/tunnels/abc/token"] != landlockFSFileRO {
				t.Fatalf("token_file access=%#x want %#x", rules["/run/voltagent-transportd/tunnels/abc/token"], landlockFSFileRO)
			}
			if rules["/usr/local/bin/voltagent-oar-runner"] != landlockFSFileExec {
				t.Fatalf("runner exec access=%#x want %#x", rules["/usr/local/bin/voltagent-oar-runner"], landlockFSFileExec)
			}
			if rules["/dev/null"] != tc.wantDevNullRW {
				t.Fatalf("/dev/null access=%#x want %#x", rules["/dev/null"], tc.wantDevNullRW)
			}
		})
	}
}

func TestApplyLandlockSafeDegradationAndCloseFDOnSyscallErrors(t *testing.T) {
	spec := landlockSpec{
		rwDirs: []string{t.TempDir()},
	}

	cases := []struct {
		name           string
		ops            func(closed *bool) landlockSyscallOps
		wantClosedFD   bool
		wantReasonPart string
	}{
		{
			name: "create_ruleset_ENOSYS",
			ops: func(closed *bool) landlockSyscallOps {
				return landlockSyscallOps{
					createRuleset: func(uint64) (int, error) { return -1, unix.ENOSYS },
					addPathRule:   func(int, string, uint64, uint64) error { return nil },
					setNoNewPrivs: func() error { return nil },
					restrictSelf:  func(int) error { return nil },
					closeFD:       func(int) error { *closed = true; return nil },
				}
			},
			wantClosedFD:   false,
			wantReasonPart: "ENOSYS",
		},
		{
			name: "add_rule_EINVAL_closes_fd",
			ops: func(closed *bool) landlockSyscallOps {
				return landlockSyscallOps{
					createRuleset: func(uint64) (int, error) { return 42, nil },
					addPathRule:   func(int, string, uint64, uint64) error { return unix.EINVAL },
					setNoNewPrivs: func() error { return nil },
					restrictSelf:  func(int) error { return nil },
					closeFD:       func(fd int) error { *closed = (fd == 42); return nil },
				}
			},
			wantClosedFD:   true,
			wantReasonPart: "EINVAL",
		},
		{
			name: "prctl_EPERM_closes_fd",
			ops: func(closed *bool) landlockSyscallOps {
				return landlockSyscallOps{
					createRuleset: func(uint64) (int, error) { return 42, nil },
					addPathRule:   func(int, string, uint64, uint64) error { return nil },
					setNoNewPrivs: func() error { return unix.EPERM },
					restrictSelf:  func(int) error { return nil },
					closeFD:       func(fd int) error { *closed = (fd == 42); return nil },
				}
			},
			wantClosedFD:   true,
			wantReasonPart: "EPERM",
		},
		{
			name: "restrict_self_EOPNOTSUPP_closes_fd",
			ops: func(closed *bool) landlockSyscallOps {
				return landlockSyscallOps{
					createRuleset: func(uint64) (int, error) { return 42, nil },
					addPathRule:   func(int, string, uint64, uint64) error { return nil },
					setNoNewPrivs: func() error { return nil },
					restrictSelf:  func(int) error { return unix.EOPNOTSUPP },
					closeFD:       func(fd int) error { *closed = (fd == 42); return nil },
				}
			},
			wantClosedFD:   true,
			wantReasonPart: "EOPNOTSUPP",
		},
		{
			name: "restrict_self_EPERM_seccomp_closes_fd",
			ops: func(closed *bool) landlockSyscallOps {
				return landlockSyscallOps{
					createRuleset: func(uint64) (int, error) { return 42, nil },
					addPathRule:   func(int, string, uint64, uint64) error { return nil },
					setNoNewPrivs: func() error { return nil },
					restrictSelf:  func(int) error { return unix.EPERM },
					closeFD:       func(fd int) error { *closed = (fd == 42); return nil },
				}
			},
			wantClosedFD:   true,
			wantReasonPart: "EPERM",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			closed := false
			st := applyLandlockWithOps(3, spec, tc.ops(&closed))
			if !st.Supported || st.Applied || st.ABIVersion != 3 {
				t.Fatalf("expected Supported=true Applied=false ABI=3, got %+v", st)
			}
			if !strings.Contains(st.Reason, tc.wantReasonPart) {
				t.Fatalf("expected reason containing %q, got %q", tc.wantReasonPart, st.Reason)
			}
			if closed != tc.wantClosedFD {
				t.Fatalf("closeFD called=%v want %v", closed, tc.wantClosedFD)
			}
		})
	}
}
