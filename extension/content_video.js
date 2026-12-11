"use strict";

(() => {
  const REWIND_THRESHOLD_S = 3.0;
  const REWIND_WINDOW_MS = 90000;
  const REWIND_MIN_COUNT = 3;
  const REWIND_EMIT_COOLDOWN_MS = 60000;

  const attachedVideos = new WeakSet();

  function safeSend(payload) {
    try {
      chrome.runtime.sendMessage(payload, () => {
        void chrome.runtime.lastError;
      });
    } catch (_err) {
      // Extension context may be invalidated on reload; ignore safely.
    }
  }

  function isIgnored(video) {
    return Boolean(document.hidden || video.muted);
  }

  function currentDomain() {
    return typeof location.hostname === "string" ? location.hostname : "";
  }

  function currentTitle() {
    return typeof document.title === "string" ? document.title : "";
  }

  function resetIfNavigated(video, st) {
    if (location.href !== st.lastHref) {
      st.lastHref = location.href;
      st.rewindTimes = [];
      st.anchorMediaTime = Number(video.currentTime) || 0;
      st.anchorWallMs = Date.now();
      st.playbackRate = Number(video.playbackRate) || 1.0;
      st.isPlaying = !video.paused && !video.ended;
    }
  }

  function attachVideo(video) {
    if (!video || attachedVideos.has(video)) {
      return;
    }
    attachedVideos.add(video);

    const st = {
      anchorMediaTime: Number(video.currentTime) || 0,
      anchorWallMs: Date.now(),
      playbackRate: Number(video.playbackRate) || 1.0,
      isPlaying: !video.paused && !video.ended,
      rewindTimes: [],
      lastRewindEmitMs: 0,
      lastHref: location.href,
    };

    video.addEventListener("play", () => {
      resetIfNavigated(video, st);
      st.anchorMediaTime = Number(video.currentTime) || 0;
      st.anchorWallMs = Date.now();
      st.playbackRate = Number(video.playbackRate) || 1.0;
      st.isPlaying = true;
      if (isIgnored(video)) {
        return;
      }
      safeSend({
        type: "video_play",
        title: currentTitle(),
        domain: currentDomain(),
        current_time_s: Math.max(0, Math.round(st.anchorMediaTime)),
        duration_s: Number.isFinite(video.duration) ? Math.max(0, Math.round(video.duration)) : 0,
      });
    });

    video.addEventListener("pause", () => {
      resetIfNavigated(video, st);
      st.anchorMediaTime = Number(video.currentTime) || 0;
      st.anchorWallMs = Date.now();
      st.isPlaying = false;
      if (isIgnored(video) || video.ended) {
        return;
      }
      safeSend({
        type: "video_paused",
        title: currentTitle(),
        domain: currentDomain(),
        current_time_s: Math.max(0, Math.round(st.anchorMediaTime)),
        duration_s: Number.isFinite(video.duration) ? Math.max(0, Math.round(video.duration)) : 0,
      });
    });

    video.addEventListener("ratechange", () => {
      const now = Date.now();
      if (st.isPlaying) {
        const elapsedS = Math.max(0, (now - st.anchorWallMs) / 1000);
        st.anchorMediaTime += elapsedS * st.playbackRate;
      }
      st.anchorWallMs = now;
      st.playbackRate = Number(video.playbackRate) || 1.0;
    });

    video.addEventListener("seeked", () => {
      resetIfNavigated(video, st);
      const now = Date.now();
      const elapsedS = st.isPlaying ? Math.max(0, (now - st.anchorWallMs) / 1000) * st.playbackRate : 0;
      const oldTime = st.anchorMediaTime + elapsedS;
      const newTime = Number(video.currentTime) || 0;

      st.anchorMediaTime = newTime;
      st.anchorWallMs = now;
      st.isPlaying = !video.paused && !video.ended;

      if (isIgnored(video)) {
        return;
      }
      if (newTime < oldTime - REWIND_THRESHOLD_S) {
        st.rewindTimes.push(now);
        st.rewindTimes = st.rewindTimes.filter((t) => t >= now - REWIND_WINDOW_MS);
        if (
          st.rewindTimes.length >= REWIND_MIN_COUNT &&
          now - st.lastRewindEmitMs >= REWIND_EMIT_COOLDOWN_MS
        ) {
          const count = st.rewindTimes.length;
          st.rewindTimes = [];
          st.lastRewindEmitMs = now;
          safeSend({
            type: "video_rewind_loop",
            title: currentTitle(),
            domain: currentDomain(),
            rewind_count: count,
            current_time_s: Math.max(0, Math.round(newTime)),
          });
        }
      }
    });

    video.addEventListener("ended", () => {
      resetIfNavigated(video, st);
      st.isPlaying = false;
      st.anchorMediaTime = Number(video.currentTime) || 0;
      st.anchorWallMs = Date.now();
      if (isIgnored(video)) {
        return;
      }
      safeSend({
        type: "video_ended",
        title: currentTitle(),
        domain: currentDomain(),
        duration_s: Number.isFinite(video.duration) ? Math.max(0, Math.round(video.duration)) : 0,
      });
    });
  }

  function scanVideos(root) {
    if (!root || typeof root.querySelectorAll !== "function") {
      return;
    }
    if (root.tagName === "VIDEO") {
      attachVideo(root);
    }
    const videos = root.querySelectorAll("video");
    for (const v of videos) {
      attachVideo(v);
    }
  }

  scanVideos(document);

  if (typeof MutationObserver === "function" && document.documentElement) {
    const observer = new MutationObserver((mutations) => {
      for (const m of mutations) {
        for (const node of m.addedNodes) {
          if (node && node.nodeType === Node.ELEMENT_NODE) {
            scanVideos(node);
          }
        }
      }
    });
    observer.observe(document.documentElement, { childList: true, subtree: true });
  }
})();
