# camouwolf

The Node.js launcher for Camouwolf, the anti-detect Chromium build, with the
same options as the Python one.

```sh
npm install camouwolf playwright-core
npx camouwolf fetch
```

```js
import { Camouwolf } from "camouwolf";

const browser = await Camouwolf({ headless: true });
const page = await browser.newPage();
await page.goto("https://example.com");
console.log(await page.title());
await browser.close();
```

This package is the `camoucore/camouwolf` launcher from
[camoucore](https://github.com/CamouBrowser/camoucore) under its own name, at
one exact camoucore version, plus the browser release it was tested with
(`camouwolf/camouwolf_pin/browser-pin.json`). `npx camouwolf mcp` serves the
browser over MCP.

- Launch options: [camoucore's camouwolf docs](https://github.com/CamouBrowser/camoucore/blob/main/python/camouwolf/docs/README.md). The TypeScript launcher takes the same options in camelCase.
- MCP server: [docs/mcp.md](https://github.com/CamouBrowser/camoucore/blob/main/typescript/core/docs/mcp.md)
- The browser: [CamouBrowser/camouwolf](https://github.com/CamouBrowser/camouwolf)

Launcher bugs and pull requests go to camoucore; browser ones to
CamouBrowser/camouwolf. This package is MIT licensed (LICENSE); the browser it
downloads is under its own licenses (Chromium's, and BSD-3-Clause for
Camouwolf's patches).
