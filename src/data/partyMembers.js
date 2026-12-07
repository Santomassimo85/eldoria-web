// Shared campaign roster: Firebase Functions can read the same JSON as Vite and the API.
import roster from "../../functions/partyRoster.json" with { type: "json" };

export const PARTY_MEMBERS = { ...roster, Unico: [] };
export const PARTY_IDS = Object.keys(roster);
export const NO_PARTY = "Senza Gruppo";
export const membersOf = (key) => PARTY_MEMBERS[key] || [];
export const rosterLabel = (key) => membersOf(key).map(({ name }) => name).join(", ");
const namesOf = (member) => [member.name, ...(member.aliases || [])];
export const PARTY_ROSTER = Object.fromEntries(
  PARTY_IDS.map((id) => [id, [...new Set(membersOf(id).flatMap(namesOf))]])
);
const normalize = (name) => String(name || "").normalize("NFD")
  .replace(/\p{M}/gu, "").replace(/[’‘`']/g, "'").toLowerCase().trim().replace(/\s+/g, " ");
export const matchesRosterMember = (member, name) =>
  Boolean(name) && namesOf(member).some((n) => normalize(n) === normalize(name));

export function getPartyByCharName(name) {
  return PARTY_IDS.find((id) => membersOf(id).some((member) => matchesRosterMember(member, name))) || NO_PARTY;
}
