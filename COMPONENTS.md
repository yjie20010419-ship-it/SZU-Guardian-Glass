# Components

- SZU Network Guardian: https://github.com/Georgeupup/szu-network-guardian (MIT). See [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- Qt / PySide6 Essentials 6.12.0 / Shiboken6 6.12.0: LGPL-3.0 option. See [LGPL-3.0](licenses/LGPL-3.0.txt) and [GPL-3.0](licenses/GPL-3.0.txt). Sources at [Qt Base](https://code.qt.io/cgit/qt/qtbase.git/), [Qt SVG](https://code.qt.io/cgit/qt/qtsvg.git/) and [Qt for Python](https://code.qt.io/cgit/pyside/pyside-setup.git/). Libraries are dynamically loaded from the PyInstaller extraction directory. Complete application source and rebuild instructions are provided to allow rebuilding with replacement compatible libraries.
- Python: https://www.python.org/ (PSF license).
- Requests: https://requests.readthedocs.io/ (Apache-2.0).
- PyInstaller: https://pyinstaller.org/ (GPL with bootloader distribution exception).
- Application icon: selected from image_gen designs. Transparent production asset prepared with image_gen. ICO generated through format conversion, 16/24/32/48/64/128/256 px.
- Other bundled dependency versions are listed in requirements-lock.txt. Original authentication protocol attribution is in THIRD_PARTY_NOTICES.md.

## Bundled notices

[Runtime notices](licenses/Runtime-Notices.txt) include CPython and its distributed notices, Requests and its NOTICE, urllib3, certifi, charset-normalizer, idna, packaging, setuptools and the vendored packages used by the executable, plus the PyInstaller distribution terms. Headings identify the distribution files. Line endings and trailing whitespace have been normalised.

The Windows Python build includes OpenSSL 3.5.9. See the [distributed terms](licenses/OpenSSL-3.5.9.txt) and the [OpenSSL source release](https://github.com/openssl/openssl/blob/openssl-3.5.9/LICENSE.txt). Microsoft runtime libraries supplied with Windows Python and Qt remain subject to their own distribution terms.

Open Settings and choose “开源许可与致谢” to read the bundled notices offline.
