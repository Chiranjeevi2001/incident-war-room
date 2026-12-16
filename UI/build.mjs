import { build } from "esbuild";
import { createHash } from "node:crypto";
import { copyFile, mkdir, readFile, writeFile } from "node:fs/promises";
await mkdir("dist", { recursive: true });
await build({
  entryPoints: ["src/App.tsx"],
  bundle: true,
  minify: true,
  outfile: "dist/app.js",
  jsx: "automatic",
});
let html = await readFile("index.html", "utf8");
for (const asset of ["app.js", "app.css"]) {
  const content = await readFile(`dist/${asset}`);
  const version = createHash("sha256").update(content).digest("hex").slice(0, 12);
  html = html.replace(`"/${asset}"`, `"/${asset}?v=${version}"`);
}
await writeFile("dist/index.html", html);
await build({ entryPoints: ["src/V1.tsx"], bundle: true, minify: true, outfile: "dist/v1.js", jsx: "automatic" });
await copyFile("v1.html", "dist/v1.html");
