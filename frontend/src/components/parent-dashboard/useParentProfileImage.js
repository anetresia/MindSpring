import { useEffect, useRef, useState } from "react";
import { API_URL, getParentProfile, isProtectedProfileImage } from "../../api";

function imageUrl(value) {
  if (!value) return "";
  try {
    const url = new URL(value, API_URL);
    if (url.protocol !== "http:" && url.protocol !== "https:") return "";
    if (isProtectedProfileImage(value) && url.origin !== new URL(API_URL).origin) return "";
    return url.href;
  } catch {
    return "";
  }
}

export default function useParentProfileImage(profileImage) {
  const original = imageUrl(profileImage);
  const [recovery, setRecovery] = useState(null);
  const pendingRef = useRef(null);
  const currentRecovery = recovery?.original === original ? recovery : null;
  const src = currentRecovery ? currentRecovery.replacement : original;

  useEffect(() => () => {
    pendingRef.current = null;
  }, []);

  async function onError() {
    if (!src || pendingRef.current?.original === original) return;
    setRecovery({ original, replacement: "" });
    if (currentRecovery || !isProtectedProfileImage(original)) {
      pendingRef.current = null;
      return;
    }

    const request = { original };
    pendingRef.current = request;
    try {
      const profile = await getParentProfile();
      const replacement = imageUrl(profile?.profile_image);
      if (pendingRef.current === request && replacement && replacement !== original) {
        setRecovery((previous) => previous?.original === original ? { original, replacement } : previous);
      }
    } catch {
      // The initials remain visible if the account or image is unavailable.
    } finally {
      if (pendingRef.current === request) pendingRef.current = null;
    }
  }

  return { src, onError };
}
