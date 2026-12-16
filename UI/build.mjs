import { build } from "esbuild";
import { mkdir, copyFile } from "node:fs/promises";
await mkdir("dist", { recursive: true });
await build({
  entryPoints: ["src/App.tsx"],
  bundle: true,
  minify: true,
  outfile: "dist/app.js",
  jsx: "automatic",
});
await build({ entryPoints: ["src/V1.tsx"], bundle: true, minify: true, outfile: "dist/v1.js", jsx: "automatic" });
await copyFile("src/style.css", "dist/app.css");
await copyFile("index.html", "dist/index.html");
await copyFile("v1.html", "dist/v1.html");
