# Third-party notices

The [MIT license](LICENSE) covers the original OS work. The following components retain their own terms.

## Remote desktop

- [noVNC 1.7.0](kit/browser/ui/vendor/novnc/) supplies the RFB client. The [authors](kit/browser/ui/vendor/novnc/AUTHORS) license the core under [MPL 2.0](kit/browser/ui/vendor/novnc/docs/LICENSE.MPL-2.0). The [license overview](kit/browser/ui/vendor/novnc/LICENSE.txt) and [source and patch record](kit/browser/ui/vendor/novnc/PROVENANCE.json) describe the selected files, browser fixes and local touch changes.
- [DES implementation](kit/browser/ui/vendor/novnc/core/crypto/des.js) contains the original BSD-style notices and conditions. The distribution also includes the [two-clause](kit/browser/ui/vendor/novnc/docs/LICENSE.BSD-2-Clause) and [three-clause](kit/browser/ui/vendor/novnc/docs/LICENSE.BSD-3-Clause) BSD texts.
- [pako](kit/browser/ui/vendor/novnc/vendor/pako/) supplies compression and decompression under the [MIT license](kit/browser/ui/vendor/novnc/vendor/pako/LICENSE), copyright 2014–2016 Vitaly Puzrin.

## Type and design

- The separate documentation site uses the docs styles from [`@j3w1/ui` 5.3.0](https://www.npmjs.com/package/@j3w1/ui/v/5.3.0), copyright 2026 j3w1, under MIT. Its HTML includes the full MIT notice and the licenses for the embedded Hack font subsets.
- Adobe's [Source Code Pro variable upright font](kit/browser/ui/static/fonts/README.md) is bundled unchanged under the [SIL Open Font License 1.1](kit/browser/ui/static/fonts/LICENSE.md).
- [j3w1 UI Theme Spec](https://github.com/j3w1/theme), version 4.0.0, is included as a [pinned selection](theme.lock.json). This pin records what the site runs today and should never serve as a model for new designs. The [bundled terms](vendor/j3w1-theme/LICENSE.md) cover the machine exports, tokens and schema under MIT and the prose in `agents/` and `exports/theme.compact.md` under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/legalcode). The selected files are unchanged.

## Delivery tooling

- [Pod 0.23.115](https://github.com/j3w1/pod/tree/27b88a53a33bd16c5dfcfee460bba7592db54d9e) is copied from `skills/pod/**` in [`j3w1/pod`](https://github.com/j3w1/pod) at commit `27b88a53a33bd16c5dfcfee460bba7592db54d9e` into [`kit/lib/pod/`](kit/lib/pod/) (with the single `VERSION` link materialized as a regular file holding the root `VERSION` bytes). OS distribution changes (shared runtime lock protection, dual `os-pod-install/v1` receipt support, managed-mode refusal of standalone updates, and OS repair advice) are applied in [`kit/lib/pod/__init__.py`](kit/lib/pod/__init__.py), [`kit/lib/pod/cli.py`](kit/lib/pod/cli.py), [`kit/lib/pod/installer.py`](kit/lib/pod/installer.py), [`kit/lib/pod/maintenance.py`](kit/lib/pod/maintenance.py), and [`kit/lib/pod/scripts/pod.py`](kit/lib/pod/scripts/pod.py); the remaining 34 files are unchanged. It is copyright 2026 j3w1 under the same [MIT license](LICENSE) as OS.
