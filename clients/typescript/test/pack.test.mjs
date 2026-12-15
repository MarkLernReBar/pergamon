/**
 * Packaging contract for the distributable client.
 *
 * `npm test` builds `dist/` before tests run, so these assertions check the
 * published metadata against what the tarball actually ships: the entry points
 * must resolve to built files, the package must carry no runtime dependencies,
 * and `prepare` must rebuild before `npm pack` or a git install. Install-from-
 * tarball and git-subfolder behavior are proven separately with
 * `example/pack-consumer.mjs` (see README "Install the packed tarball").
 */

import assert from "node:assert/strict";
import { access, readFile } from "node:fs/promises";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import path from "node:path";

const packageDir = fileURLToPath(new URL("..", import.meta.url));
const manifest = JSON.parse(await readFile(path.join(packageDir, "package.json"), "utf8"));

test("the package is a distributable 0.2.0 with no runtime dependencies", async () => {
  assert.equal(manifest.version, "0.2.0");
  assert.equal(manifest.type, "module");
  assert.equal(manifest.license, "Apache-2.0");
  assert.deepEqual(manifest.dependencies ?? {}, {});
  assert.equal(manifest.engines?.node, ">=18.17");
  assert.ok(
    (manifest.devDependencies?.typescript ?? "").length > 0,
    "typescript stays a devDependency: consumers never compile",
  );
});

test("package metadata points at the public repository subfolder", () => {
  assert.equal(manifest.repository?.type, "git");
  assert.equal(manifest.repository?.url, "git+https://github.com/MarkLernReBar/pergamon.git");
  assert.equal(manifest.repository?.directory, "clients/typescript");
  assert.equal(manifest.bugs?.url, "https://github.com/MarkLernReBar/pergamon/issues");
  assert.equal(
    manifest.homepage,
    "https://github.com/MarkLernReBar/pergamon/tree/main/clients/typescript#readme",
  );
});

test("the tarball keeps dist and README and ships built entry points", async () => {
  assert.ok(manifest.files?.includes("dist"), "files must include dist");
  assert.ok(manifest.files?.includes("README.md"), "files must include README.md");
  assert.equal(manifest.main, "./dist/index.js");
  assert.equal(manifest.types, "./dist/index.d.ts");
  assert.deepEqual(manifest.exports, {
    ".": {
      types: "./dist/index.d.ts",
      import: "./dist/index.js",
    },
  });
  for (const relative of ["dist/index.js", "dist/index.d.ts", "README.md"]) {
    await assert.doesNotReject(
      () => access(path.join(packageDir, relative)),
      `${relative} must exist after the build that npm test runs first`,
    );
  }
});

test("prepare rebuilds so npm pack and git installs carry built files", () => {
  assert.equal(manifest.scripts?.prepare, "npm run build");
  assert.equal(manifest.scripts?.build, "tsc -p tsconfig.json");
});
