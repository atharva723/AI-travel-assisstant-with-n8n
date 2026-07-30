/**
 * Snami Travel clone — Lenis smooth scroll + GSAP ScrollTrigger (text)
 */

(function () {
  "use strict";

  const prefersReducedMotion = window.matchMedia(
    "(prefers-reduced-motion: reduce)"
  ).matches;

  function debounce(fn, wait) {
    let t;
    return function () {
      clearTimeout(t);
      t = setTimeout(fn, wait);
    };
  }

  /* ---------- Lenis (smooth scroll) ---------- */
  let lenis = null;
  if (!prefersReducedMotion && typeof Lenis !== "undefined") {
    lenis = new Lenis({
      lerp: 0.065,
      wheelMultiplier: 0.92,
      touchMultiplier: 1.55,
      smoothWheel: true,
      syncTouch: false,
      anchors: true,
    });

    lenis.on("scroll", function () {
      if (typeof ScrollTrigger !== "undefined") {
        ScrollTrigger.update();
      }
    });

    if (typeof gsap !== "undefined") {
      gsap.ticker.add(function (time) {
        lenis.raf(time * 1000);
      });
      gsap.ticker.lagSmoothing(0);
    } else {
      function raf(time) {
        lenis.raf(time);
        requestAnimationFrame(raf);
      }
      requestAnimationFrame(raf);
    }
  }

  /* ---------- Hero video fallback ---------- */
  const video = document.querySelector(".hero-video");
  const videoWrap = document.querySelector(".hero-video-wrap");
  if (video && videoWrap) {
    video.addEventListener("error", function () {
      videoWrap.classList.add("no-video");
    });
  }

  /* ---------- GSAP + ScrollTrigger (text) ---------- */
  if (typeof gsap === "undefined" || typeof ScrollTrigger === "undefined") {
    return;
  }

  gsap.registerPlugin(ScrollTrigger);

  const onResize = debounce(function () {
    if (lenis) {
      lenis.resize();
    }
    ScrollTrigger.refresh();
  }, 200);
  window.addEventListener("resize", onResize, { passive: true });

  if (prefersReducedMotion) {
    gsap.set(".hero-line-inner, .hero-cta-label, .reveal-inner, .reveal-fade-up", {
      opacity: 1,
      y: 0,
      yPercent: 0,
    });
    return;
  }

  const heroLines = gsap.utils.toArray(".hero-line-inner");
  const heroCta = document.querySelector(".hero-cta-label");
  const heroVideoWrap = document.querySelector(".hero-video-wrap");

  /* Hero headline + CTA — on load (not ScrollTrigger; avoids invisible text until scroll with Lenis) */
  const heroTl = gsap.timeline({
    defaults: { ease: "power3.out" },
    delay: 0.12,
  });

  heroTl
    .from(heroLines, {
      yPercent: 108,
      opacity: 0,
      duration: 1.15,
      stagger: 0.14,
    })
    .from(
      heroCta,
      {
        y: 28,
        opacity: 0,
        duration: 0.85,
      },
      "-=0.55"
    );

  if (heroVideoWrap) {
    gsap.fromTo(
      heroVideoWrap,
      { scale: 1.08, yPercent: 2 },
      {
        scale: 1,
        yPercent: -4,
        ease: "none",
        scrollTrigger: {
          trigger: ".hero",
          start: "top top",
          end: "bottom top",
          scrub: true,
        },
      }
    );
  }

  gsap.utils.toArray(".reveal-line").forEach(function (block) {
    const inners = block.querySelectorAll(".reveal-inner");
    gsap.from(inners, {
      yPercent: 100,
      opacity: 0,
      duration: 1,
      ease: "power3.out",
      stagger: 0.1,
      scrollTrigger: {
        trigger: block,
        start: "top 88%",
        end: "top 50%",
        toggleActions: "play none none reverse",
      },
    });
  });

  const fadeBlocks = gsap.utils.toArray(".reveal-fade-up");
  if (fadeBlocks.length) {
    gsap.set(fadeBlocks, { opacity: 0, y: 36 });
    ScrollTrigger.batch(fadeBlocks, {
      interval: 0.12,
      batchMax: 4,
      start: "top 89%",
      once: true,
      onEnter: function (batch) {
        gsap.to(batch, {
          opacity: 1,
          y: 0,
          duration: 1,
          ease: "power3.out",
          stagger: 0.14,
          overwrite: true,
        });
      },
    });
  }

  if (document.fonts && document.fonts.ready) {
    document.fonts.ready.then(function () {
      ScrollTrigger.refresh();
    });
  } else {
    ScrollTrigger.refresh();
  }
})();
