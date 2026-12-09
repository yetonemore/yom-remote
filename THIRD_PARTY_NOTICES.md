# Third-party notices

Yet One More Remote (this repository) is Apache-2.0. See LICENSE and NOTICE.

Nothing in this audit is GPL, AGPL, LGPL, or CC-BY-NC. One item is flagged unknown: the kit files inside the pinned Themes snapshot (`yom-themes/`) have no licence file of their own. Details are in the flag section. Nothing was removed.

Versions in the Python tables are what `pip download` resolved on 2026-10-21 for the ranges in pyproject.toml, except openai-codex, which is the pinned version. Licence names are the wheel METADATA fields (`License-Expression`, else `License`, else the classifier), checked against the licence file inside the wheel when the classifier only said "BSD License".

## Vendored in this repository

| Component | Path | Licence | Required notice |
|---|---|---|---|
| htmx 1.9.12 | `src/agent_bridge/web/static/htmx.min.js` | 0BSD (upstream tag v1.9.12) | The minified file has no licence header. The upstream text is below. 0BSD does not require attribution. |
| TweetNaCl Java port | `android/app/src/main/java/com/iwebpp/crypto/TweetNacl.java` | MIT | Keep `android/app/src/main/java/com/iwebpp/crypto/LICENSE`. Copyright (c) 2014-present tom zhou <appnet.link@gmail.com>. |
| Gradle Wrapper | `android/gradle/wrapper/gradle-wrapper.jar` (Gradle 9.6.0) | Apache-2.0 | The jar contains META-INF/LICENSE (Apache-2.0). No separate NOTICE file is in the jar. |
| Pinned Themes bundle | `src/agent_bridge/web/static/app/yom-themes/` | Mixed. See below. | Do not edit these files here. `tests/test_yom_themes_pin.py` checks their hashes. |

### htmx 1.9.12 (Zero-Clause BSD)

Confirmed from https://github.com/bigskysoftware/htmx/blob/v1.9.12/LICENSE (raw file). The string `version:"1.9.12"` is in the vendored file.

```
Zero-Clause BSD
=============

Permission to use, copy, modify, and/or distribute this software for
any purpose with or without fee is hereby granted.

THE SOFTWARE IS PROVIDED “AS IS” AND THE AUTHOR DISCLAIMS ALL
WARRANTIES WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES
OF MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE
FOR ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY
DAMAGES WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN
AN ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT
OF OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.
```

### Pinned Themes bundle (`yom-themes`)

`src/agent_bridge/web/static/app/yom-themes/yom-themes.json` pins bundle `d8bc816f6bad0f8821f274d93d8884bd9520605a280fef01fa0f60d9fe31d306`.

| Piece inside the pin | Licence in the snapshot | Flag |
|---|---|---|
| `themes/classic/` | `theme.json` says MIT. No LICENSE file in the pin. | Known declaration, incomplete notice. Not a copyleft flag. |
| `themes/_fixtures/every-variant/` | MIT-style LICENSE (copyright placeholder). | Compatible. |
| `themes/_fixtures/every-variant/fonts/` | First-party test fonts. `fonts/LICENSE` says they are generated test assets "under the same MIT licence as the repository." | Compatible. The sentence names MIT. Left unchanged so the pin hash stays valid. |
| `kit/` (`app.css`, `appearance.js`, `boot.js`, stylesheets, `icons.svg`, `grain.png`, and the other pinned kit files) | No licence file in the snapshot. | **Unknown** until the next pin from yom-themes, which is Apache-2.0 on its own branch. Same owner. Not edited here. |

## Android dependencies (declared, not copied into the tree)

From `android/app/build.gradle`. These are not vendored source.

| Component | Scope | Licence |
|---|---|---|
| androidx.webkit:webkit:1.17.0 | implementation | Apache-2.0 (AndroidX) |
| androidx.browser:browser:1.8.0 | implementation | Apache-2.0 (AndroidX) |
| androidx.biometric:biometric:1.1.0 | implementation | Apache-2.0 (AndroidX). POM licence: The Apache Software License, Version 2.0. It brings AndroidX annotation, core, fragment, activity, appcompat, and lifecycle, which are Apache-2.0. |
| junit:junit:4.13.2 | testImplementation | EPL-1.0 |

JUnit is test-only. It is not packaged in the APK. EPL-1.0 is not on the incompatibility list for this audit (GPL, AGPL, LGPL static, CC-BY-NC, unknown). No flag.

## Direct Python dependencies

| Package | Version read | How it is required | Licence from wheel METADATA |
|---|---|---|---|
| PyYAML | 6.0.3 | dependencies | MIT |
| aiosqlite | 0.22.1 | dependencies | MIT. Copyright (c) 2022 Amethyst Reese. Keep that notice. |
| fastapi | 0.158.1 | dependencies | MIT (`License-Expression`) |
| uvicorn | 0.54.0 | dependencies, extra `standard` | BSD-3-Clause |
| Jinja2 | 3.1.6 | dependencies | BSD-3-Clause. Copyright 2007 Pallets. The classifier only says "BSD License"; the wheel's LICENSE.txt is the 3-clause text. Keep that notice. |
| python-multipart | 0.0.32 | dependencies | Apache-2.0 |
| websockets | 17.3 | dependencies | BSD-3-Clause |
| openai-codex | 0.147.0 | dependencies, exact pin | Apache-2.0. The wheel has no licence file; METADATA `License-Expression` is Apache-2.0. |
| pytest | 9.1.1 | optional `dev` | MIT |
| pytest-asyncio | 1.4.0 | optional `dev` | Apache-2.0 |
| httpx | 0.28.1 | optional `dev` | BSD-3-Clause |

BSD-3-Clause packages must keep their copyright notice, conditions, and disclaimer in a distribution. Those texts ship inside each wheel. This repository does not copy their source.

### Extras pulled by a direct dependency

| Package | Version read | Pulled by | Licence |
|---|---|---|---|
| httptools | 0.9.0 | uvicorn[standard] | MIT. Copyright (c) 2015 MagicStack Inc. The wheel also carries vendor notices for http-parser (MIT) and llhttp (MIT). |
| python-dotenv | 1.2.4 | uvicorn[standard] | BSD-3-Clause |
| watchfiles | 1.3.0 | uvicorn[standard] | MIT |
| uvloop | not installed here | uvicorn[standard], excluded on Windows | PyPI 0.23.0 classifiers: MIT and Apache-2.0. Not resolved on this machine. |

`click` and `h11` are transitive dependencies of uvicorn (BSD-3-Clause and MIT on the wheels read the same day). They are not direct requirements.

## Flags

| Item | Flag | Why it is not a remove |
|---|---|---|
| Pinned `kit/` files | **Unknown** licence file inside the snapshot | Same-owner snapshot of yom-themes. The pin forbids editing it in this pull request. The yom-themes repository licence is Apache-2.0 on its own branch. A later sync can carry that licence into the pin. |
| Everything else above | No GPL, AGPL, LGPL, or CC-BY-NC | MIT, BSD-3-Clause, 0BSD, Apache-2.0, MIT-CMU is not in this repo, and EPL-1.0 is test-only. |

No vendored font from a third party is in this repository. The only `.woff2` files are the pinned fixture fonts described above.
