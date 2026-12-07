export const SORAN_AUTH_UID = "ipAONmlrnmgb2p9ncTbOLlY75cT2";
export const ZARETH_CHAR_ID = "ipAONmlrnmgb2p9ncTbOLlY75cT2__zareth";

export const MULTI_CHAR_ACCOUNTS = {
  [SORAN_AUTH_UID]: [
    { id: SORAN_AUTH_UID, label: "Soran" },
    { id: ZARETH_CHAR_ID, label: "Zareth" },
  ],
};

// A requested character ID is trusted only if it belongs to the verified account.
export function resolveCharacterId(authUid, requestedId) {
  return MULTI_CHAR_ACCOUNTS[authUid]?.some(({ id }) => id === requestedId)
    ? requestedId
    : authUid;
}
