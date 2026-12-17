package oar

// LandlockStatus describes Linux Landlock probing and enforcement for a spawned
// OAR runner process.
type LandlockStatus struct {
	Supported  bool   `json:"supported"`
	Applied    bool   `json:"applied"`
	ABIVersion int    `json:"abi_version"`
	Reason     string `json:"reason"`
}

type landlockSpec struct {
	rwDirs    []string
	roFiles   []string
	execFiles []string
}
