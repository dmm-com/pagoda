export const STORAGE_ACCESS_REACTIVATION_KEY =
  "airone.iframeStorageAccessReactivation";

export const clearStorageAccessReactivationMarker = (): void => {
  try {
    sessionStorage.removeItem(STORAGE_ACCESS_REACTIVATION_KEY);
  } catch {
    // Storage can be unavailable in restricted browser contexts.
  }
};
