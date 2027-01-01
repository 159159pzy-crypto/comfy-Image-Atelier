/* One single-workbench browsing session across the existing resource views. */
globalThis.SinglePoolUI = (() => {
  const lastSection = {};
  let session = null, navigation = null;

  function sections(profile) {
    if (profile === "krea2") return ["character", "clothing", "motif"];
    const tags = [...SECTIONS, "artist"];
    return profile === "moss_image" ? [...tags, "motif"] : tags;
  }
  function sectionLabel(profile, key) {
    if (profile === "krea2" && key === "character") return "人物";
    return SECTION_META[key]?.label || { artist: "画师", motif: "母题" }[key];
  }
  function surface(section) {
    if (section === "motif") return document.getElementById("kreaMotifsDialog");
    return document.getElementById("poolDrawer");
  }
  function source(section) { return section === "motif" ? "krea2" : "anima"; }
  function renderNavigation() {
    const { profile, section } = session;
    if (!navigation) {
      navigation = document.createElement("nav");
      navigation.className = "single-pool-navigation";
      navigation.setAttribute("aria-label", "提示词池资源分类");
      navigation.addEventListener("click", event => {
        const button = event.target.closest("button[data-pool-section]");
        if (button) void select(button.dataset.poolSection);
      });
      for (const key of sections(profile)) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "button ghost compact";
        button.dataset.poolSection = key;
        button.textContent = sectionLabel(profile, key);
        button.title = button.textContent;
        navigation.append(button);
      }
    }
    const header = surface(section).querySelector(".drawer-header");
    if (navigation.parentElement !== header) header.append(navigation);
    for (const button of navigation.children)
      button.setAttribute("aria-pressed", String(section === button.dataset.poolSection));
    return navigation.querySelector('[aria-pressed="true"]');
  }
  function closeSurface(section, switchingSection = false) {
    if (section === "motif") motionDialog(surface(section), false, { immediate: true, restoreFocus: false });
    else closePool({ switchingSection });
  }
  function surfaceClosed() {
    if (!session) return;
    session = null;
    navigation?.remove();
    navigation = null;
    delete document.body.dataset.singlePool;
    document.getElementById("singleFavoriteOpen")?.focus({ preventScroll: true });
  }
  function close() {
    if (!session) return;
    closeSurface(session.section);
    surfaceClosed();
  }
  async function select(section) {
    if (!session || !sections(session.profile).includes(section) || section === session.section) return;
    const previous = session.section;
    const scrollLeft = navigation?.scrollLeft || 0;
    if (previous && surface(previous) !== surface(section)) closeSurface(previous, true);
    session.section = section;
    lastSection[session.profile] = section;
    if (source(section) === "anima") {
      sharedFavoritesView("anima").section = section;
      sharedFavoritesRememberView();
    }
    document.body.dataset.singlePool = section;
    const sectionTab = renderNavigation();
    try {
      // Switch the visible drawer and its focus in the same frame, even if the catalog is still loading.
      const options = previous ? { immediate: true, focusTarget: sectionTab } : undefined;
      const loading = section === "motif" ? openKreaMotifBrowser(options) : openPool(section, options);
      navigation.scrollLeft = scrollLeft;
      await loading;
    } catch (error) {
      if (session?.section === section) toast(error.message);
    }
  }
  function open() {
    if (session || !singleWorkbenchActive()) return;
    const profile = currentProfile();
    SinglePoolText.captureTarget();
    session = { profile, section: null };
    const initial = profile === "moss_image" && document.getElementById("mossFavoriteSource")?.value === "motif" ? "motif" : "character";
    return select(sections(profile).includes(lastSection[profile]) ? lastSection[profile] : initial);
  }
  function refresh() {
    if (!session || !navigation || session.profile === "krea2") return;
    if (!sections(session.profile).includes(session.section)) { close(); return; }
    const focused = navigation.contains(document.activeElement) ? document.activeElement.dataset.poolSection : null;
    const scroll = navigation.scrollLeft;
    navigation.remove(); navigation = null;
    const active = renderNavigation();
    navigation.scrollLeft = scroll;
    if (focused) (navigation.querySelector(`[data-pool-section="${focused}"]`) || active)?.focus({preventScroll:true});
  }
  function toggle(id, text) {
    if (!session) return false;
    const { section, profile } = session;
    const owner = source(section);
    const separator = profile === "krea2" || owner === "krea2" ? "\n" : ", ";
    return SinglePoolText.toggle({ source: owner, section, id, text, separator });
  }
  return {
    open, close, surfaceClosed, toggle, refresh,
    active: () => Boolean(session), current: section => session?.section === section,
    section: () => session?.section, profile: () => session?.profile, source: () => session && source(session.section),
    has: id => Boolean(session && SinglePoolText.has(source(session.section), session.section, id)),
    ids: () => session ? SinglePoolText.ids(source(session.section), session.section) : [],
  };
})();
