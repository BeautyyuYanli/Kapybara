module github.com/BeautyyuYanli/Kapybara/apps/kapy/daemon

go 1.25.0

require github.com/BeautyyuYanli/Kapybara/packages/voltagent-transportd v0.0.0

require (
	github.com/coder/websocket v1.8.15 // indirect
	golang.org/x/net v0.57.0 // indirect
	golang.org/x/sys v0.47.0 // indirect
	golang.org/x/text v0.40.0 // indirect
)

replace github.com/BeautyyuYanli/Kapybara/packages/voltagent-transportd => ../../../packages/voltagent-transportd
