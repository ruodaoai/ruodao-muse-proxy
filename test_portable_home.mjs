// No user profile, network access or real Python installation needed.
import { strict as assert } from "node:assert";
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";

const fixture = mkdtempSync(join(tmpdir(), "muse-home-"));
process.env.RUODAO_MUSE_HOME = fixture;
try {
  const { installInfo, writeState, SITE_DIR, serviceEnv } = await import("./bin/core.mjs");
  const old = join(fixture, "previous", "site-packages");
  writeState({ mode: "portable", sitePackages: old });
  assert.equal(installInfo().sitePackages, old);
  for (const lib of ["uvicorn", "fastapi", "websocket", "pydantic", "requests", "multipart"]) {
    mkdirSync(join(SITE_DIR, lib), { recursive: true });
    writeFileSync(join(SITE_DIR, lib, "__init__.py"), "");
  }
  assert.equal(installInfo().sitePackages, SITE_DIR);
  assert.ok(serviceEnv().PYTHONPATH.startsWith(SITE_DIR));
  writeState({ mode: "venv", sitePackages: "" });
  assert.equal(installInfo().sitePackages, "");
  console.log("PASS portable home relocation and venv isolation");
} finally {
  rmSync(fixture, { recursive: true, force: true });
}
