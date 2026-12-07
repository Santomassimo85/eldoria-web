import { test } from "node:test";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { membersOf, PARTY_ROSTER, getPartyByCharName, rosterLabel } from "../src/data/partyMembers.js";
import { charactersOf } from "../src/data/parties.js";
import { resolveCharacterId, SORAN_AUTH_UID, ZARETH_CHAR_ID } from "../src/utils/multiCharAccounts.js";

test("Enox uses the same four characters in its roster and session generator", () => {
  const names = ["Makenna", "Temistocle", "Lael", "Zareth"];
  assert.deepEqual(membersOf("ENOX").map((member) => member.name), names);
  assert.deepEqual(charactersOf("ENOX"), names);
  assert.equal(rosterLabel("ENOX"), names.join(", "));
  const zareth = membersOf("ENOX").find((m) => m.name === "Zareth");
  assert.equal(zareth.race, "Umano");
  assert.equal(zareth.class, "Guerriero");
  assert.ok(existsSync(new URL("../public" + zareth.image, import.meta.url)));
  assert.equal(PARTY_ROSTER.ENOX.filter((name) => name === "Zareth").length, 1);
});

test("current party aliases work without restoring former members", () => {
  assert.equal(getPartyByCharName(" ZARETH "), "ENOX");
  assert.equal(getPartyByCharName("Temistocle Sottocolle Milo"), "ENOX");
  assert.equal(getPartyByCharName("Soran"), "LEAF");
  assert.equal(getPartyByCharName("Zethir Nightwhisper"), "LEAF");
  assert.equal(getPartyByCharName("Garroth Tel’Arion"), "AMEA");
  assert.equal(getPartyByCharName("Tinkle Muschioverde"), "LAC");
  for (const name of ["Palar", "Aksel", "Dante", "Kael & Mora"])
    assert.equal(getPartyByCharName(name), "Senza Gruppo");
});

test("the assistant honors the active hero only on that hero's account", () => {
  assert.equal(resolveCharacterId(SORAN_AUTH_UID, ZARETH_CHAR_ID), ZARETH_CHAR_ID);
  assert.equal(resolveCharacterId(SORAN_AUTH_UID, SORAN_AUTH_UID), SORAN_AUTH_UID);
  assert.equal(resolveCharacterId(SORAN_AUTH_UID, "unrelated"), SORAN_AUTH_UID);
  assert.equal(resolveCharacterId("unrelated", ZARETH_CHAR_ID), "unrelated");
});
