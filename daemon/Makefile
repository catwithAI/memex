# Build the release binary into .build/release/memex-daemon.
.PHONY: build release test run-headless clean

DEVELOPER_DIR := $(shell xcode-select -p 2>/dev/null)
XCODE_TESTING := $(DEVELOPER_DIR)/Platforms/MacOSX.platform/Developer/Library/Frameworks/Testing.framework/Testing

# Command Line Tools installs ship Swift Testing outside SwiftPM's default
# framework search path; the toolset only exists to bridge that gap locally.
ifeq ($(wildcard $(XCODE_TESTING)),)
TEST_FLAGS := --toolset toolset.clt.json
else
TEST_FLAGS :=
endif

build:
	swift build

release:
	swift build -c release

test:
	swift test $(TEST_FLAGS)

run-headless:
	swift run memex-daemon --no-monitors

clean:
	swift package clean