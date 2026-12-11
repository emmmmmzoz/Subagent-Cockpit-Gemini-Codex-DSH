import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import * as esbuild from "esbuild";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const srcDir = path.join(__dirname, "src");
const distDir = path.join(__dirname, "dist");
fs.mkdirSync(distDir, { recursive: true });

const result = await esbuild.build({
  entryPoints: [path.join(srcDir, "app.ts")],
  bundle: true,
  minify: true,
  format: "iife",
  target: ["es2022"],
  write: false,
  platform: "browser",
});

const jsCode = result.outputFiles[0].text;
const cssCode = fs.readFileSync(path.join(srcDir, "styles.css"), "utf8");

// Escape closing script tags safely for inline HTML embedding
const safeJs = jsCode.replace(/<\/script>/gi, "<\\/script>");

const html = `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Subagent Cockpit</title>
<style>
${cssCode}
</style>
</head>
<body>
<div id="root"></div>
<script>
${safeJs}
</script>
</body>
</html>
`;

const outPath = path.join(distDir, "cockpit.html");
fs.writeFileSync(outPath, html, { encoding: "utf8" });
console.log(`Built ${outPath} (${Buffer.byteLength(html, "utf8")} bytes)`);
