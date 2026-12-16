//go:build !linux

package oar

import "os/exec"

// ProbeLandlock reports Landlock as unsupported on non-Linux operating systems.
func ProbeLandlock() LandlockStatus {
	return LandlockStatus{
		Supported:  false,
		Applied:    false,
		ABIVersion: 0,
		Reason:     "unsupported_os",
	}
}

func startCmdWithLandlock(cmd *exec.Cmd, _ landlockSpec, enabled bool) (LandlockStatus, error) {
	st := ProbeLandlock()
	if !enabled {
		st.Reason = "disabled"
	}
	return st, cmd.Start()
}
