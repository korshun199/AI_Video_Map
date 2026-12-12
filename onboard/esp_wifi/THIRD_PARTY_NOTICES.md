# Third-Party Notices

## Espressif `eppp_link`

This repository vendors the `eppp_link` component from:

- Project: [Espressif `esp-protocols`](https://github.com/espressif/esp-protocols)
- Commit: `62cc0482b2ea077a0e1a25e306c2bd4e64fea258`
- Component version: 1.1.5
- License: Apache License 2.0

The vendored copy omits upstream examples, tests, and component-registry metadata. It also carries these local hardening changes:

- Reset the PPP retry counter after a successful connection and define `0` retries as unlimited.
- Validate UART read/write return values and reject short or oversized transfers.
- Clarify the retry Kconfig help and valid range.

The upstream license remains at `components/eppp_link/LICENSE`; the local changes use the same Apache-2.0 license.
