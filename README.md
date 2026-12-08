# Manpage Explorer

**Expose. Explore. Explain.**

Manpage Explorer is a read-only browser for locally installed Linux manual pages, combining a searchable manual inventory with native manual rendering, full-text search and local cross-reference navigation.

Current release: **0.1.9**

Repository: <https://github.com/linspectacles/manpage-explorer>

<p align="center">
  <a href="https://github.com/linspectacles/linspectacles/blob/main/screenshots/applets/manpage-explorer.png">
    <img
      src="https://raw.githubusercontent.com/linspectacles/linspectacles/main/screenshots/applets/manpage-explorer.png"
      alt="Manpage Explorer screenshot"
      width="900"
    >
  </a>
</p>

## Overview

Manpage Explorer answers a focused question: **which manual pages are available on this Linux system, and how can they be searched and read?**

The applet reads locally installed manual sources and presents their rendered contents. It does not obtain missing manuals from the internet or infer documentation that is not available from its sources.

## Highlights

- Explicit **Scan Manpages** acquisition from local manual directories, including default-language and English manual pages.
- Native manual rendering through `man`, with the original Repolindo reader colour schemes and semantic highlighting.
- Unified search across manual names, descriptions and indexed contents, with exact-name and section-specific lookups such as `mount(8)`.
- Manual section filtering and a resizable Horizontal / Vertical inventory and reader layout.
- Local manual cross-reference navigation, session-only reading history, favourites and Find within the displayed manual.
- Persistent local catalogue and search index, with cancellable scanning and reuse of unchanged successful renderings.

## Data sources and acquisition

- `manpath` for configured manual directories, where available.
- `MANPATH` and conventional local manual directories as discovery fallbacks, including `/usr/local/share/man/`, `/usr/share/man/`, `/usr/local/man/` and `/usr/man/`.
- Locally installed manual files, including supported compressed sources and resolvable symbolic-link and `.so` aliases.
- `man` for native local-file rendering.
- A user-local SQLite catalogue and full-text index derived from rendered manual contents.

Full-text search uses SQLite FTS5 where available, with word and phrase matching as a fallback. Unresolvable aliases and acquisition or rendering failures are not treated as successfully rendered manuals.

The first scan is initiated explicitly through **Scan Manpages**. During acquisition, **Stop Scan** allows cancellation. A completed scan can be repeated through **Scan Again** to reflect changes to the installed manuals. The previous valid catalogue remains available during scanning and is retained if a replacement scan is cancelled or fails.

## Interface

Manpage Explorer follows the LinSpectacles inventory and splitter conventions, using a dedicated manual reader in place of Metadata Details. A single search field operates across the acquired catalogue and indexed manual contents, while the Section selector filters the available records. Selecting a manual displays its rendered text.

The applet's **Options** surface provides **Configuration**, **Sources**, **Export** and **About**. Configuration includes reader colours, font size, panel layout and scan controls. Sources documents the actual local acquisition interfaces and the directories recorded by the last completed scan. Export supports selectable inventory fields in Plain Text, CSV, JSON and Markdown, or the selected rendered manual in Plain Text.

Manual rendering normalisation, semantic highlighting, reader palettes and search query parsing are derived from [Repolindo](https://github.com/brunonlinespace/repolindo); the original reader palettes are retained independently of the application theme.

## Read-only and scope boundaries

Manpage Explorer reads existing local manual sources without elevated privileges. It does not install packages, modify manual sources, download documentation or perform online repository harvesting. The generated catalogue and rendered text are stored in a user-local cache; original manual files are not copied into a harvested library.

## Useful keyboard shortcuts

| Command | Shortcut |
| --- | --- |
| Show / hide Manual Page panel | `F3` |
| Toggle Horizontal / Vertical layout | `Ctrl+L` |
| Scan / stop scan | `Shift+F5` |
| Options | `Ctrl+/` |
| Find in manual | `Ctrl+F` |
| Next match | `Ctrl+G` |
| Previous match | `Ctrl+Shift+G` |
| Back | `Alt+Left` |
| Forward | `Alt+Right` |
| Toggle favourite | `Ctrl+D` |
| Select manual section 1–9, where present | `Ctrl+1`–`Ctrl+9` |

## Running from source

The supplied source is directly runnable on Linux. The Python-side requirements are:

- Python 3.10 or later.
- PyQt6 for the graphical interface.

Create a local virtual environment if you do not already have the required Python packages in the environment you want to use:

The standalone launcher imports the `linspectacles_manpage_explorer` package. If your extracted source folder has a different name (for example, `manpage-explorer-main` after downloading from GitHub), rename it to `linspectacles_manpage_explorer` first. Run the following commands from its parent directory:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install PyQt6
python3 linspectacles_manpage_explorer/standalone.py
```

Linux commands and local files mentioned in **Data sources and acquisition** are applet-specific runtime inputs. The native `man` formatter must support local-file rendering; available compression support depends on the local installation. `manpath` is optional, and SQLite FTS5 enables ranked full-text search.

## LinSpectacles Hub

This applet can run independently, but it can also be installed and used inside **[LinSpectacles Hub](https://github.com/linspectacles/linspectacles-hub)**.

LinSpectacles Hub is the optional workbench for the LinSpectacles applet family. It provides shared applet discovery, navigation and management while each applet remains independently runnable.

To install a portable or user applet through the Hub, open **Configuration... → Applets** and add the applet ZIP. Once discovered, the applet can be enabled and opened from the Hub navigation.

System-installed applets are discovered by the Hub from its system applet store and remain managed by the system package manager.

## Source layout and LinSpectacles integration

The applet source is contained in:

```text
linspectacles_manpage_explorer/
├── __init__.py
├── applet.json
├── LICENSE
├── README.md
├── standalone.py
└── manpage_explorer/
    ├── __init__.py
    ├── _support.py
    ├── applet.py
    ├── discovery_engine.py
    ├── export_engine.py
    ├── icon.png
    ├── library_engine.py
    ├── reader.py
    ├── search_engine.py
    └── qa/
        ├── test_backend.py
        └── test_export_safety.py
```

`applet.json` defines the applet's LinSpectacles identity and integration metadata. `standalone.py` provides direct standalone launching, while the applet entrypoint allows the same manual browser to run inside LinSpectacles Hub.

## Configuration

Presentation preferences and favourites are persisted through Qt user-scope settings for `brunonlinespace/Manpage Explorer`. Reading history is kept only for the current session. The generated catalogue and index are stored under `$XDG_CACHE_HOME/brunonlinespace/manpage-explorer/`, defaulting to `~/.cache/brunonlinespace/manpage-explorer/`. Removing the cache requires a new scan and does not remove installed manuals.

## Scope

Manpage Explorer is intentionally specialist. GNU Info, general package documentation, kernel documentation collections, and online manual acquisition remain outside this release. The applet does not replace other LinSpectacles inspectors or the Encyclopedia.

## License

GNU General Public License v3.0 or later. See [`LICENSE`](LICENSE).

## Links

- LinSpectacles organisation: <https://github.com/linspectacles/>
- LinSpectacles Hub: <https://github.com/linspectacles/linspectacles-hub>
- LinSpectacles Fedora COPR: <https://copr.fedorainfracloud.org/coprs/brunonlinespace/linspectacles/>
- Repository: <https://github.com/linspectacles/manpage-explorer>
- Issues: <https://github.com/linspectacles/manpage-explorer/issues>

<p align="center">
  <a href="https://github.com/linspectacles/manpage-explorer">
    <img
      src="manpage_explorer/icon.png"
      alt="Manpage Explorer"
      width="256"
    >
  </a>
</p>
