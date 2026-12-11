(() => {
  "use strict";

  const MEAL_SLOTS = [
    { key: "breakfast", label: "Snídaně" },
    { key: "morning_snack", label: "Dopolední svačina" },
    { key: "lunch", label: "Oběd" },
    { key: "afternoon_snack", label: "Odpolední svačina" },
    { key: "dinner", label: "Večeře" },
    { key: "evening_snack", label: "Večerní svačina" },
  ];

  const MODEL_NAMES = {
    "gemini-4-hydrogen": "Gemini 4 Hydrogen",
    "gemini-3.8-flash": "Gemini 3.8 Flash",
    "gemini-3.6-flash": "Gemini 3.6 Flash",
    "gemini-3.5-flash-lite": "Gemini 3.5 Flash-Lite",
    "gemini-3.1-flash-lite": "Gemini 3.1 Flash-Lite",
  };

  const SLOT_LABELS = Object.fromEntries(MEAL_SLOTS.map((s) => [s.key, s.label]));
  const RING_CIRCUMFERENCE = 2 * Math.PI * 50; // r=50

  let themeChoice = localStorage.getItem("kalorie_theme") || "light";

  function applyTheme(choice) {
    themeChoice = ["light", "dark", "auto"].includes(choice) ? choice : "light";
    localStorage.setItem("kalorie_theme", themeChoice);
    const prefersDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
    const effective = themeChoice === "auto" ? (prefersDark ? "dark" : "light") : themeChoice;
    document.documentElement.dataset.theme = effective;
    const metaTheme = document.querySelector('meta[name="theme-color"]');
    if (metaTheme) metaTheme.content = effective === "dark" ? "#141210" : "#f5f1e8";
    document.querySelectorAll("[data-theme-choice]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.themeChoice === themeChoice);
    });
  }

  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    if (themeChoice === "auto") applyTheme("auto");
  });

  // --- App State ---
  let currentDate = formatLocalDate(new Date());
  let currentDayData = null;
  let draftMeal = null; // { meal_name, meal_type, items, assumptions, clarification_question, interaction_id, editingMealId }
  let selectedImageFile = null;
  let selectedMode = localStorage.getItem("kalorie_ai_mode") === "fast" ? "fast" : "accurate";
  let showDetailNutrients = localStorage.getItem("kalorie_show_details") !== "false";
  let currentUser = null;
  let authMode = "login"; // 'login' | 'register'
  let inviteRequired = false;
  let deferredInstallPrompt = null;
  let expandedMealIds = new Set();
  let collapsedSlots = new Set();
  let activeGoalPreset = "rest";
  let goalPresetsCache = null;
  let lastMissingBarcode = null;
  let activeTab = "diary";
  let savedFavoritesCache = [];
  let savedRecentCache = [];
  let coachHistory = [];
  let coachImageFile = null;
  let coachBusy = false;
  let analyzeBusy = false;

  // --- DOM refs ---
  const el = (id) => document.getElementById(id);

  function formatLocalDate(d) {
    const year = d.getFullYear();
    const month = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    return `${year}-${month}-${day}`;
  }

  function shiftDate(isoDate, deltaDays) {
    const [y, m, d] = isoDate.split("-").map(Number);
    const dt = new Date(y, m - 1, d + deltaDays);
    return formatLocalDate(dt);
  }

  function prettyDate(isoDate) {
    const today = formatLocalDate(new Date());
    const yesterday = shiftDate(today, -1);
    const tomorrow = shiftDate(today, 1);
    if (isoDate === today) return "Dnes";
    if (isoDate === yesterday) return "Včera";
    if (isoDate === tomorrow) return "Zítra";
    const [y, m, d] = isoDate.split("-").map(Number);
    return new Date(y, m - 1, d).toLocaleDateString("cs-CZ", {
      weekday: "short",
      day: "numeric",
      month: "numeric",
    });
  }

  function showToast(msg, durationMs = 2600) {
    const toast = el("toast");
    toast.textContent = msg;
    toast.classList.remove("hidden");
    clearTimeout(showToast._timer);
    showToast._timer = setTimeout(() => toast.classList.add("hidden"), durationMs);
  }

  async function api(url, options = {}, timeoutMs = 75000) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const res = await fetch(url, { ...options, signal: controller.signal });
      const data = await res.json().catch(() => ({}));
      if (res.status === 401 && !url.startsWith("/api/auth/")) {
        showAuthOverlay();
        throw new Error(data.detail || "Vyžadováno přihlášení.");
      }
      if (!res.ok) {
        throw new Error(data.detail || `Chyba serveru (${res.status})`);
      }
      return data;
    } catch (err) {
      if (err.name === "AbortError") {
        throw new Error("Vypršel časový limit požadavku (75 s). Zkus to prosím znovu.");
      }
      throw err;
    } finally {
      clearTimeout(timer);
    }
  }

  const EYE_ICON_SVG = `<svg class="ico ico-sm" viewBox="0 0 24 24"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12Z"/><circle cx="12" cy="12" r="3"/></svg>`;
  const EYE_OFF_ICON_SVG = `<svg class="ico ico-sm" viewBox="0 0 24 24"><path d="M10.6 10.6a2 2 0 1 0 2.8 2.8"/><path d="M9.9 5.1A10.7 10.7 0 0 1 12 5c6.5 0 10 7 10 7a17.7 17.7 0 0 1-3.3 4.3"/><path d="M6.6 6.6A17.7 17.7 0 0 0 2 12s3.5 7 10 7a10.4 10.4 0 0 0 5.4-1.5"/><path d="M3 3l18 18"/></svg>`;

  function setPasswordFieldVisibility(btn, visible) {
    const targetId = btn?.dataset?.togglePassword;
    const input = targetId ? el(targetId) : null;
    if (!input) return;
    input.type = visible ? "text" : "password";
    btn.setAttribute("aria-pressed", String(visible));
    const isApiKey = targetId.includes("ApiKey");
    const label = visible
      ? isApiKey
        ? "Skrýt API klíč"
        : "Skrýt heslo"
      : isApiKey
        ? "Zobrazit API klíč"
        : "Zobrazit heslo";
    btn.setAttribute("aria-label", label);
    btn.title = label;
    btn.innerHTML = visible ? EYE_OFF_ICON_SVG : EYE_ICON_SVG;
  }

  function resetPasswordVisibility() {
    document.querySelectorAll("[data-toggle-password]").forEach((btn) => {
      setPasswordFieldVisibility(btn, false);
    });
  }

  function openRecoveryKeyModal(code, title = "Ulož si obnovovací kód", desc = null) {
    if (!code) return;
    if (el("recoveryModalTitle")) el("recoveryModalTitle").textContent = title;
    if (desc && el("recoveryModalDesc")) el("recoveryModalDesc").textContent = desc;
    if (el("recoveryKeyValue")) el("recoveryKeyValue").textContent = code;
    el("recoveryKeyModal")?.classList.remove("hidden");
  }

  function closeRecoveryKeyModal() {
    el("recoveryKeyModal")?.classList.add("hidden");
    if (el("recoveryKeyValue")) el("recoveryKeyValue").textContent = "";
  }

  function setAuthMode(mode) {
    authMode = mode === "register" ? "register" : mode === "reset" ? "reset" : "login";
    const isReg = authMode === "register";
    const isReset = authMode === "reset";
    document.querySelectorAll(".auth-tab").forEach((t) => {
      t.classList.toggle("active", !isReset && t.dataset.authMode === authMode);
    });
    el("authForm")?.classList.toggle("hidden", isReset);
    el("resetPasswordForm")?.classList.toggle("hidden", !isReset);
    el("authRegisterExtras")?.classList.toggle("hidden", !isReg);
    el("authInviteInput")?.classList.toggle("hidden", !isReg || !inviteRequired);
    el("forgotPasswordLink")?.classList.toggle("hidden", isReg || isReset);
    el("authPasswordInput").autocomplete = isReg ? "new-password" : "current-password";
    const confirmInput = el("authPasswordConfirmInput");
    if (confirmInput) {
      confirmInput.required = isReg;
      if (!isReg) confirmInput.value = "";
    }
    resetPasswordVisibility();
    el("authSubmitBtn").textContent = isReg ? "Vytvořit účet" : "Přihlásit se";
    el("authSubtitle").textContent = isReset
      ? "Zadej uživatelské jméno, obnovovací kód (KAI-...) nebo dočasný kód (TMP-...) a nové heslo."
      : isReg
        ? "Vytvoř si účet. Tvůj deník i Gemini API klíč budou oddělené od ostatních."
        : "Přihlas se do svého kalorického deníku.";
    el("authError")?.classList.add("hidden");
    if (isReset) {
      const existingUser = el("authUsernameInput")?.value.trim();
      if (existingUser && el("resetUsernameInput") && !el("resetUsernameInput").value) {
        el("resetUsernameInput").value = existingUser;
      }
      el("resetRecoveryKeyInput")?.focus();
    }
  }

  function showAuthOverlay() {
    el("authOverlay")?.classList.remove("hidden");
    el("authUsernameInput")?.focus();
  }

  function hideAuthOverlay() {
    el("authOverlay")?.classList.add("hidden");
    if (el("authPasswordInput")) el("authPasswordInput").value = "";
    if (el("authPasswordConfirmInput")) el("authPasswordConfirmInput").value = "";
    if (el("authApiKeyInput")) el("authApiKeyInput").value = "";
    if (el("authInviteInput")) el("authInviteInput").value = "";
    if (el("resetRecoveryKeyInput")) el("resetRecoveryKeyInput").value = "";
    if (el("resetNewPasswordInput")) el("resetNewPasswordInput").value = "";
    if (el("resetNewPasswordConfirmInput")) el("resetNewPasswordConfirmInput").value = "";
    resetPasswordVisibility();
    el("authError")?.classList.add("hidden");
  }

  function updateAccountUI() {
    if (!currentUser) return;
    if (el("accountUsername")) el("accountUsername").textContent = currentUser.username;
    const badge = el("accountKeyBadge");
    if (badge) {
      if (currentUser.has_api_key) {
        badge.textContent = `Klíč OK (${currentUser.api_key_hint || "nastaven"})`;
      } else {
        badge.textContent = "Klíč nenastaven";
      }
    }
    el("missingKeyBanner")?.classList.toggle("hidden", Boolean(currentUser.has_api_key));
    const rkBadge = el("recoveryKeyStatusBadge");
    if (rkBadge) {
      rkBadge.textContent = currentUser.has_recovery_key ? "Aktivní ✓" : "Nenastaven";
    }
    const rkBtn = el("regenRecoveryBtn");
    if (rkBtn) {
      rkBtn.textContent = currentUser.has_recovery_key ? "Vygenerovat nový kód" : "Vytvořit kód";
    }
    if (el("accurateModelSelect")) {
      el("accurateModelSelect").value = currentUser.accurate_model || "gemini-4-hydrogen";
    }
    if (el("waterGoalInput")) {
      el("waterGoalInput").value = currentUser.water_goal_ml || 2500;
    }
    if (el("supplementsConfigInput")) {
      el("supplementsConfigInput").value = (currentUser.supplements || []).join(", ");
    }
    if (currentUser.tdee_profile) {
      const tp = currentUser.tdee_profile;
      if (el("calcSex")) el("calcSex").value = tp.sex || "male";
      if (el("calcAge")) el("calcAge").value = tp.age ?? 28;
      if (el("calcHeight")) el("calcHeight").value = tp.height_cm ?? 180;
      if (el("calcWeight")) el("calcWeight").value = tp.weight_kg ?? 80;
      if (el("calcActivity")) el("calcActivity").value = String(tp.activity ?? "1.55");
      if (el("calcGoalMode")) el("calcGoalMode").value = String(tp.goal_delta ?? "0");
    }
  }

  async function handleAuthSubmit(e) {
    e.preventDefault();
    const username = el("authUsernameInput").value.trim();
    const password = el("authPasswordInput").value;
    const errEl = el("authError");
    errEl.classList.add("hidden");

    if (authMode === "register") {
      if (password.length < 6) {
        errEl.textContent = "Heslo musí mít alespoň 6 znaků.";
        errEl.classList.remove("hidden");
        el("authPasswordInput")?.focus();
        return;
      }
      const passwordConfirm = el("authPasswordConfirmInput")?.value || "";
      if (password !== passwordConfirm) {
        errEl.textContent = "Hesla se neshodují. Zkontroluj prosím obě pole.";
        errEl.classList.remove("hidden");
        el("authPasswordConfirmInput")?.focus();
        return;
      }
    }

    const btn = el("authSubmitBtn");
    btn.disabled = true;

    try {
      const endpoint = authMode === "register" ? "/api/auth/register" : "/api/auth/login";
      const body =
        authMode === "register"
          ? {
              username,
              password,
              gemini_api_key: el("authApiKeyInput").value.trim() || null,
              invite_code: el("authInviteInput").value.trim() || null,
            }
          : { username, password };

      const res = await api(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      currentUser = res.user;
      updateAccountUI();
      restoreCoachHistory();
      hideAuthOverlay();
      showToast(authMode === "register" ? `Vítej, ${currentUser.username}! ✓` : `Přihlášen jako ${currentUser.username} ✓`);
      if (res.recovery_key) {
        openRecoveryKeyModal(
          res.recovery_key,
          "Účet vytvořen — ulož si obnovovací kód",
          "Tento kód se zobrazuje pouze jednou. Ulož si ho na bezpečné místo (např. do správce hesel) — použiješ ho, kdybys někdy zapomněl heslo."
        );
      }
      await loadDay();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    } finally {
      btn.disabled = false;
    }
  }

  async function handleResetPasswordSubmit(e) {
    e.preventDefault();
    const username = el("resetUsernameInput")?.value.trim() || "";
    const recoveryKey = el("resetRecoveryKeyInput")?.value.trim() || "";
    const newPassword = el("resetNewPasswordInput")?.value || "";
    const confirmPassword = el("resetNewPasswordConfirmInput")?.value || "";
    const errEl = el("authError");
    errEl.classList.add("hidden");

    if (newPassword.length < 6) {
      errEl.textContent = "Nové heslo musí mít alespoň 6 znaků.";
      errEl.classList.remove("hidden");
      el("resetNewPasswordInput")?.focus();
      return;
    }
    if (newPassword !== confirmPassword) {
      errEl.textContent = "Nová hesla se neshodují. Zkontroluj prosím obě pole.";
      errEl.classList.remove("hidden");
      el("resetNewPasswordConfirmInput")?.focus();
      return;
    }

    const btn = el("resetPasswordSubmitBtn");
    btn.disabled = true;
    try {
      const res = await api("/api/auth/reset-password", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          username,
          recovery_key: recoveryKey,
          new_password: newPassword,
        }),
      });
      currentUser = res.user;
      updateAccountUI();
      restoreCoachHistory();
      hideAuthOverlay();
      setAuthMode("login");
      showToast("Heslo bylo obnoveno a jsi přihlášen ✓");
      if (res.recovery_key) {
        openRecoveryKeyModal(
          res.recovery_key,
          "Nový obnovovací kód",
          res.used_temp_code
            ? "Jednorázový resetovací kód byl použit a zneplatněn. Ulož si prosím tento nový trvalý obnovovací kód pro budoucí použití."
            : "Původní obnovovací kód byl použit a zneplatněn. Ulož si prosím tento nový kód pro případné budoucí obnovení hesla."
        );
      }
      await loadDay();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    } finally {
      btn.disabled = false;
    }
  }

  async function handleChangePasswordSubmit(e) {
    e.preventDefault();
    const currentPassword = el("currentPasswordInput")?.value || "";
    const newPassword = el("newPasswordInput")?.value || "";
    const confirmPassword = el("newPasswordConfirmInput")?.value || "";
    const errEl = el("changePasswordError");
    errEl.classList.add("hidden");

    if (newPassword.length < 6) {
      errEl.textContent = "Nové heslo musí mít alespoň 6 znaků.";
      errEl.classList.remove("hidden");
      el("newPasswordInput")?.focus();
      return;
    }
    if (newPassword !== confirmPassword) {
      errEl.textContent = "Nová hesla se neshodují.";
      errEl.classList.remove("hidden");
      el("newPasswordConfirmInput")?.focus();
      return;
    }

    const btn = el("changePasswordBtn");
    btn.disabled = true;
    try {
      await api("/api/account/password", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          current_password: currentPassword,
          new_password: newPassword,
        }),
      });
      el("currentPasswordInput").value = "";
      el("newPasswordInput").value = "";
      el("newPasswordConfirmInput").value = "";
      resetPasswordVisibility();
      showToast("Heslo úspěšně změněno ✓");
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    } finally {
      btn.disabled = false;
    }
  }

  async function handleRegenerateRecoveryKey(e) {
    e.preventDefault();
    const currentPassword = el("regenPasswordInput")?.value || "";
    const errEl = el("regenRecoveryError");
    errEl.classList.add("hidden");
    if (!currentPassword) return;

    const btn = el("regenRecoveryBtn");
    btn.disabled = true;
    try {
      const res = await api("/api/account/recovery-key/regenerate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ current_password: currentPassword }),
      });
      currentUser = res.user;
      updateAccountUI();
      el("regenPasswordInput").value = "";
      resetPasswordVisibility();
      openRecoveryKeyModal(
        res.recovery_key,
        "Nový obnovovací kód",
        "Ulož si tento kód na bezpečné místo. Zobrazuje se jen jednou a případný předchozí kód už neplatí."
      );
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    } finally {
      btn.disabled = false;
    }
  }

  async function handleSaveApiKey(e) {
    e.preventDefault();
    const keyVal = el("accountApiKeyInput").value.trim();
    const btn = el("saveApiKeyBtn");
    btn.disabled = true;
    try {
      const res = await api("/api/account/api-key", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ gemini_api_key: keyVal }),
      });
      currentUser = res.user;
      el("accountApiKeyInput").value = "";
      resetPasswordVisibility();
      updateAccountUI();
      showToast(keyVal ? "Gemini API klíč uložen ✓" : "Vlastní API klíč odebrán");
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
    }
  }

  async function handleAccurateModelChange(e) {
    const chosen = e.target.value;
    try {
      const res = await api("/api/account/preferences", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ accurate_model: chosen }),
      });
      currentUser = res.user;
      updateAccountUI();
      showToast(`Model změněn na ${chosen} ✓`);
    } catch (err) {
      updateAccountUI();
      showToast(err.message);
    }
  }

  async function handleSaveHabitsConfig(e) {
    e.preventDefault();
    const waterGoal = Number(el("waterGoalInput").value) || 2500;
    const supps = el("supplementsConfigInput")
      .value.split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    try {
      const res = await api("/api/account/preferences", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ water_goal_ml: waterGoal, supplements: supps }),
      });
      currentUser = res.user;
      updateAccountUI();
      showToast("Voda a suplementy uloženy ✓");
      await loadDay();
    } catch (err) {
      showToast(err.message);
    }
  }

  async function handleLogout() {
    try {
      await api("/api/auth/logout", { method: "POST" });
    } catch {
      // ignore
    }
    currentUser = null;
    currentDayData = null;
    coachHistory = [];
    clearCoachImage();
    if (el("coachMessages")) el("coachMessages").innerHTML = "";
    el("coachEmptyState")?.classList.remove("hidden");
    closeReviewPanel();
    setAuthMode("login");
    showAuthOverlay();
    showToast("Odhlášeno");
  }

  function updateFavoritesDateBanner() {
    const banner = el("favTargetDateBanner");
    if (!banner) return;
    const isToday = currentDate === formatLocalDate(new Date());
    banner.classList.toggle("hidden", isToday);
    if (!isToday && el("favTargetDateText")) {
      el("favTargetDateText").textContent = `Přidáváš do dne: ${prettyDate(currentDate)} (${currentDate})`;
    }
  }

  function updateTodayPill() {
    const isToday = currentDate === formatLocalDate(new Date());
    el("jumpTodayBtn")?.classList.toggle("hidden", isToday);
    updateFavoritesDateBanner();
  }

  function updateOnlineStatus() {
    el("offlineBanner")?.classList.toggle("hidden", navigator.onLine !== false);
  }

  function applyUrlLaunchParams() {
    try {
      const params = new URLSearchParams(window.location.search);
      const tab = params.get("tab");
      const focus = params.get("focus");
      const validTabs = new Set(["diary", "favorites", "coach", "stats", "goals"]);
      if (tab && validTabs.has(tab)) {
        switchTab(tab);
      }
      if (focus === "add" && (!tab || tab === "diary")) {
        el("mealTextInput")?.focus();
      }
      if (tab || focus) {
        window.history.replaceState({}, "", window.location.pathname);
      }
    } catch {
      // ignore malformed URL params
    }
  }

  function applySelectedMode(mode) {
    selectedMode = mode === "fast" ? "fast" : "accurate";
    localStorage.setItem("kalorie_ai_mode", selectedMode);
    document.querySelectorAll("#modeToggle .mode-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.mode === selectedMode);
    });
  }

  async function bootstrapAuth() {
    el("datePicker").value = currentDate;
    el("dateDisplay").textContent = prettyDate(currentDate);
    updateTodayPill();
    applySelectedMode(selectedMode);
    updateOnlineStatus();
    try {
      const status = await api("/api/auth/status");
      inviteRequired = Boolean(status.invite_required);
      if (status.authenticated && status.user) {
        currentUser = status.user;
        updateAccountUI();
        restoreCoachHistory();
        hideAuthOverlay();
        await loadDay();
        applyUrlLaunchParams();
      } else {
        setAuthMode(status.has_users ? "login" : "register");
        showAuthOverlay();
      }
    } catch {
      showAuthOverlay();
    }
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // --- Navigation & Date ---

  function setDate(isoDate) {
    currentDate = isoDate;
    el("datePicker").value = isoDate;
    el("dateDisplay").textContent = prettyDate(isoDate);
    updateTodayPill();
    loadDay();
    if (activeTab === "stats") {
      loadWeeklyStats();
      loadWeightHistory();
    }
  }

  function switchTab(tabName) {
    activeTab = tabName;
    document.querySelectorAll(".tab-panel").forEach((p) => {
      p.classList.toggle("active", p.id === `tab-${tabName}`);
    });
    document.querySelectorAll(".nav-item").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tabName);
    });

    // Context-aware topbar: Date navigator on Diary/Stats, Search on Favorites/Profile, New Chat on Coach
    const showSearch = tabName === "favorites" || tabName === "goals";
    const showNewChat = tabName === "coach";
    el("dateNav")?.classList.toggle("hidden", showSearch || showNewChat);
    el("topbarSearchWrap")?.classList.toggle("hidden", !showSearch);
    el("newCoachChatBtn")?.classList.toggle("hidden", !showNewChat);
    const searchInput = el("topbarSearchInput");
    if (searchInput) {
      searchInput.value = "";
      el("topbarSearchClear")?.classList.add("hidden");
      searchInput.placeholder =
        tabName === "favorites" ? "Hledat v jídlech..." : "Hledat v nastavení...";
    }
    if (tabName === "goals") filterSettings("");

    if (tabName === "favorites") {
      updateFavoritesDateBanner();
      loadFavoritesAndRecent();
    }
    if (tabName === "stats") {
      loadWeeklyStats();
      loadWeightHistory();
    }
    if (tabName === "goals") loadGoalsForm();
  }

  // --- Diary Loading & Rendering ---

  function czechMealsCount(n) {
    if (n === 1) return "1 jídlo";
    if (n >= 2 && n <= 4) return `${n} jídla`;
    return `${n} jídel`;
  }

  function updateCopyYesterdayBar(data) {
    const bar = el("copyYesterdayCard");
    if (!bar) return;
    const mealCount = (data?.meals || []).length;
    const prevCount = Number(data?.prev_day_meal_count || 0);
    const show = mealCount === 0 && prevCount > 0;
    bar.classList.toggle("hidden", !show);
    if (show) {
      const prevDate = shiftDate(currentDate, -1);
      const isToday = currentDate === formatLocalDate(new Date());
      const btnLabel = isToday ? "Zkopírovat včerejšek" : `Zkopírovat ${prettyDate(prevDate)}`;
      if (el("copyYesterdayBtn")) {
        el("copyYesterdayBtn").textContent = `${btnLabel} (${czechMealsCount(prevCount)})`;
      }
      if (el("copyYesterdayHint")) {
        el("copyYesterdayHint").textContent = isToday
          ? "Dnes ještě nic nemáš — můžeš převzít včerejší den."
          : "Tento den je prázdný — můžeš zkopírovat předchozí den.";
      }
    }
  }

  async function handleCopyYesterday() {
    const btn = el("copyYesterdayBtn");
    if (!btn || btn.disabled) return;
    const sourceDate = shiftDate(currentDate, -1);
    btn.disabled = true;
    try {
      const res = await api(`/api/day/${currentDate}/copy-from/${sourceDate}`, {
        method: "POST",
      });
      showToast(`Zkopírováno ${czechMealsCount(res.copied)} ✓`);
      await loadDay();
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
    }
  }

  async function loadDay() {
    try {
      currentDayData = await api(`/api/day/${currentDate}`);
      renderSummary(currentDayData);
      if (currentDayData.habits) renderHabits(currentDayData.habits);
      updateCopyYesterdayBar(currentDayData);
      renderMealSlots(currentDayData.meals);
    } catch (err) {
      showToast(err.message);
    }
  }

  function renderHabits(habits) {
    const waterMl = habits.water_ml || 0;
    const goalMl = habits.water_goal_ml || 2500;
    el("waterText").textContent = `${waterMl} / ${goalMl} ml`;
    const pct = goalMl > 0 ? Math.min((waterMl / goalMl) * 100, 100) : 0;
    el("waterBar").style.width = `${pct}%`;

    const checkedSet = new Set(habits.checked || []);
    const chipsEl = el("supplementsChips");
    const list = habits.supplements || [];
    if (!list.length) {
      chipsEl.innerHTML = "";
      return;
    }
    chipsEl.innerHTML = list
      .map((name) => {
        const isOn = checkedSet.has(name);
        return `<button type="button" class="supp-chip ${isOn ? "checked" : ""}" data-toggle-supp="${escapeHtml(name)}">${isOn ? "✓" : "○"} ${escapeHtml(name)}</button>`;
      })
      .join("");
  }

  async function updateWaterDelta(deltaMl) {
    const prevWater = Number(currentDayData?.habits?.water_ml || 0);
    try {
      const habits = await api(`/api/habits/${currentDate}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ water_delta_ml: deltaMl }),
      });
      if (currentDayData) currentDayData.habits = habits;
      renderHabits(habits);
      if (deltaMl > 0) checkWaterEasterEgg(prevWater, habits);
    } catch (err) {
      showToast(err.message);
    }
  }

  async function toggleSupplement(name) {
    try {
      const habits = await api(`/api/habits/${currentDate}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ toggle_supplement: name }),
      });
      renderHabits(habits);
    } catch (err) {
      showToast(err.message);
    }
  }

  function renderSummary(data) {
    const { goals, totals, remaining } = data;
    const dayMode = data.day_mode === "training" ? "training" : "rest";
    document.querySelectorAll("[data-day-mode]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.dayMode === dayMode);
    });
    const ratio = goals.daily_kcal > 0 ? totals.kcal / goals.daily_kcal : 0;
    const clamped = Math.min(Math.max(ratio, 0), 1);

    const ring = el("kcalRingFg");
    ring.style.strokeDasharray = String(RING_CIRCUMFERENCE);
    ring.style.strokeDashoffset = String(RING_CIRCUMFERENCE * (1 - clamped));
    ring.classList.toggle("over", remaining.kcal < 0);

    el("kcalRemaining").textContent = Math.round(Math.abs(remaining.kcal));
    el("kcalRemainingLabel").textContent = remaining.kcal < 0 ? "navíc kcal" : "zbývá kcal";
    el("kcalEaten").textContent = `${Math.round(totals.kcal)} kcal`;
    el("kcalGoal").textContent = `${Math.round(goals.daily_kcal)} kcal`;
    const pctDone = goals.daily_kcal > 0 ? Math.round((totals.kcal / goals.daily_kcal) * 100) : 0;
    if (el("kcalPercent")) el("kcalPercent").textContent = `${pctDone} %`;

    updateMacroBar("protein", totals.protein_g, goals.protein_g);
    updateMacroBar("carbs", totals.carbs_g, goals.carbs_g);
    updateMacroBar("fat", totals.fat_g, goals.fat_g);
    updateMacroBar("sugar", totals.sugar_g || 0, goals.sugar_g || 50, true);
    updateMacroBar("satFat", totals.saturated_fat_g || 0, goals.saturated_fat_g || 20, true);
    updateMacroBar("fiber", totals.fiber_g || 0, goals.fiber_g || 30, false, 1);
    updateMacroBar("salt", totals.salt_g || 0, goals.salt_g || 5, true, 1);
  }

  function updateMacroBar(name, value, goal, isUpperLimit = false, decimals = 0) {
    const pct = goal > 0 ? Math.min((value / goal) * 100, 100) : 0;
    const textEl = el(`${name}Text`);
    const barEl = el(`${name}Bar`);
    if (textEl) {
      const valStr = decimals > 0 ? Number(value).toFixed(decimals) : Math.round(value);
      const goalStr = decimals > 0 ? Number(goal).toFixed(decimals) : Math.round(goal);
      textEl.textContent = `${valStr} / ${goalStr} g`;
    }
    if (barEl) {
      barEl.style.width = `${pct}%`;
      if (isUpperLimit) barEl.classList.toggle("over-limit", value > goal);
    }
  }

  function renderMealSlots(meals) {
    const container = el("mealsContainer");
    const grouped = Object.fromEntries(MEAL_SLOTS.map((s) => [s.key, []]));
    for (const m of meals) {
      if (grouped[m.meal_type]) grouped[m.meal_type].push(m);
      else grouped.lunch.push(m);
    }

    const PRIMARY_SLOTS = new Set(["breakfast", "lunch", "dinner"]);
    const visibleSlots = MEAL_SLOTS.filter(
      (slot) => PRIMARY_SLOTS.has(slot.key) || grouped[slot.key].length > 0
    );

    container.innerHTML = visibleSlots
      .map((slot) => {
        const slotMeals = grouped[slot.key];
        const slotKcal = slotMeals.reduce((sum, m) => sum + m.total_kcal, 0);
        const slotP = slotMeals.reduce((sum, m) => sum + m.total_protein_g, 0);
        const slotC = slotMeals.reduce((sum, m) => sum + m.total_carbs_g, 0);
        const slotF = slotMeals.reduce((sum, m) => sum + m.total_fat_g, 0);
        const isSlotCollapsed = collapsedSlots.has(slot.key);

        const totalMacroKcal = slotP * 4 + slotC * 4 + slotF * 9;
        const pPct = totalMacroKcal > 0 ? ((slotP * 4) / totalMacroKcal) * 100 : 0;
        const cPct = totalMacroKcal > 0 ? ((slotC * 4) / totalMacroKcal) * 100 : 0;
        const fPct = totalMacroKcal > 0 ? ((slotF * 9) / totalMacroKcal) * 100 : 0;

        const macroSub =
          slotMeals.length > 0
            ? `<div class="slot-macros-row">
                <span class="slot-macro-col"><i class="m-dot p"></i>Bíl. <b>${Math.round(slotP)}g</b></span>
                <span class="slot-macro-col"><i class="m-dot c"></i>Sach. <b>${Math.round(slotC)}g</b></span>
                <span class="slot-macro-col"><i class="m-dot f"></i>Tuky <b>${Math.round(slotF)}g</b></span>
              </div>`
            : `<div class="slot-macros-empty">Zatím nic nezapsáno</div>`;

        const macroStrip =
          totalMacroKcal > 0
            ? `<div class="slot-macro-strip" aria-hidden="true">
                <span class="strip-p" style="width:${pPct.toFixed(1)}%"></span>
                <span class="strip-c" style="width:${cPct.toFixed(1)}%"></span>
                <span class="strip-f" style="width:${fPct.toFixed(1)}%"></span>
              </div>`
            : "";

        const body =
          slotMeals.length === 0 || isSlotCollapsed
            ? ""
            : `<div class="slot-body">${slotMeals
                .map((m) => {
                  const isExpanded = expandedMealIds.has(m.id);
                  return `
          <div class="meal-entry ${isExpanded ? "expanded" : ""}" data-meal-id="${m.id}">
            <button type="button" class="meal-summary-row" data-toggle-meal="${m.id}">
              <span class="meal-summary-title">${escapeHtml(m.meal_name)}</span>
              <span class="meal-summary-right">
                <span class="meal-summary-kcal">${Math.round(m.total_kcal)} kcal</span>
                <span class="chevron">${isExpanded ? "▴" : "▾"}</span>
              </span>
            </button>
            ${
              isExpanded
                ? `
            <div class="meal-details-drawer">
              <div class="meal-details-top">
                <div>
                  <div class="meal-entry-macros">
                    <span class="inline-m"><i class="m-dot p"></i>Bílkoviny ${m.total_protein_g.toFixed(1)} g</span>
                    <span class="inline-m"><i class="m-dot c"></i>Sacharidy ${m.total_carbs_g.toFixed(1)} g</span>
                    <span class="inline-m"><i class="m-dot f"></i>Tuky ${m.total_fat_g.toFixed(1)} g</span>
                  </div>
                  <div class="meal-entry-micros detail-only">
                    Cukry ${(m.total_sugar_g || 0).toFixed(1)} g ·
                    Nas. tuky ${(m.total_saturated_fat_g || 0).toFixed(1)} g ·
                    Vláknina ${(m.total_fiber_g || 0).toFixed(1)} g ·
                    Sůl ${(m.total_salt_g || 0).toFixed(1)} g
                  </div>
                </div>
                <div class="meal-entry-actions">
                  <button class="icon-btn ${m.is_favorite ? "fav-active" : ""}" data-action="fav" data-id="${m.id}" title="Oblíbené">★</button>
                  <button class="icon-btn" data-action="edit" data-id="${m.id}" title="Upravit">✎</button>
                  <button class="icon-btn" data-action="delete" data-id="${m.id}" title="Smazat">🗑</button>
                </div>
              </div>
              <div class="meal-items-mini">
                ${m.items
                  .map(
                    (it) => `
                  <div>
                    <span>${escapeHtml(it.name)} (${Math.round(it.estimated_grams)} g)</span>
                    <span>${Math.round(it.kcal)} kcal</span>
                  </div>`
                  )
                  .join("")}
              </div>
            </div>`
                : ""
            }
          </div>`;
                })
                .join("")}</div>`;

        return `
        <div class="slot-card ${slotMeals.length === 0 ? "slot-empty-card" : ""}">
          <button type="button" class="slot-header" data-toggle-slot="${slot.key}">
            <div class="slot-header-main">
              <div class="slot-header-top">
                <h3>${slot.label}</h3>
                <div class="slot-header-right">
                  <span class="slot-kcal">${Math.round(slotKcal)} kcal</span>
                  ${slotMeals.length > 0 ? `<span class="chevron">${isSlotCollapsed ? "▾" : "▴"}</span>` : ""}
                </div>
              </div>
              ${macroSub}
            </div>
          </button>
          ${macroStrip}
          ${body}
        </div>`;
      })
      .join("");
  }

  async function setDayMode(mode) {
    try {
      await api(`/api/habits/${currentDate}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ day_mode: mode }),
      });
      await loadDay();
      showToast(mode === "training" ? "Přepnuto na Tréninkový den 🏋️" : "Přepnuto na Netréninkový den 🛋️");
    } catch (err) {
      showToast(err.message);
    }
  }

  // --- AI Analyze & Review Flow ---

  async function compressImageFile(file, maxDim = 1024, quality = 0.8) {
    try {
      const bitmap = await createImageBitmap(file);
      const scale = Math.min(1, maxDim / Math.max(bitmap.width, bitmap.height));
      const width = Math.max(1, Math.round(bitmap.width * scale));
      const height = Math.max(1, Math.round(bitmap.height * scale));
      const canvas = document.createElement("canvas");
      canvas.width = width;
      canvas.height = height;
      const ctx = canvas.getContext("2d");
      ctx.drawImage(bitmap, 0, 0, width, height);
      bitmap.close();

      const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", quality));
      if (!blob) return file;
      const baseName = (file.name || "meal").replace(/\.[^.]+$/, "");
      return new File([blob], `${baseName}.jpg`, { type: "image/jpeg" });
    } catch {
      return file;
    }
  }

  // --- Live AI Analyzing Animation ---

  let analyzingTimerId = null;
  let analyzingStepId = null;

  function startAnalyzingAnimation(hasImage) {
    const card = el("analyzingCard");
    const stepEl = el("analyzingStepText");
    const timerEl = el("analyzingTimer");
    const modelEl = el("analyzingModelLabel");
    if (!card) return;

    const steps = hasImage
      ? [
          "Optimalizuji a odesílám fotku…",
          "Gemini prohlíží porce na talíři…",
          "Rozpoznávám jednotlivé ingredience…",
          "Počítám kalorie, makra a skryté tuky…",
          "Sestavuji přehlednou tabulku…",
        ]
      : [
          "Rozkládám jídlo na položky…",
          "Odhaduji gramáže a suroviny…",
          "Počítám kalorie, cukry a nasycené tuky…",
          "Sestavuji přehlednou tabulku…",
        ];

    const accurateId = currentUser?.accurate_model || "gemini-4-hydrogen";
    const accurateLabel = `${MODEL_NAMES[accurateId] || "Gemini 4 Hydrogen"} 🎯`;
    const modelText = selectedMode === "fast" ? "Gemini 3.5 Flash-Lite ⚡" : accurateLabel;
    if (modelEl) modelEl.textContent = modelText;

    let stepIdx = 0;
    const startedAt = performance.now();
    stepEl.textContent = steps[0];
    timerEl.textContent = "0.0 s";

    if (hasImage) el("imagePreviewWrap")?.classList.add("scanning");
    card.classList.remove("hidden");
    card.scrollIntoView({ behavior: "smooth", block: "nearest" });

    clearInterval(analyzingTimerId);
    clearInterval(analyzingStepId);

    analyzingTimerId = setInterval(() => {
      const secs = (performance.now() - startedAt) / 1000;
      timerEl.textContent = `${secs.toFixed(1)} s`;
    }, 100);

    analyzingStepId = setInterval(() => {
      stepIdx = Math.min(stepIdx + 1, steps.length - 1);
      stepEl.textContent = steps[stepIdx];
    }, 2200);
  }

  function stopAnalyzingAnimation() {
    clearInterval(analyzingTimerId);
    clearInterval(analyzingStepId);
    analyzingTimerId = null;
    analyzingStepId = null;
    el("analyzingCard")?.classList.add("hidden");
    el("imagePreviewWrap")?.classList.remove("scanning");
  }

  async function handleAnalyzeSubmit(e) {
    e.preventDefault();
    if (analyzeBusy) return;
    const text = el("mealTextInput").value.trim();
    const errorBox = el("analyzeError");
    errorBox.classList.add("hidden");

    if (!text && !selectedImageFile) {
      errorBox.textContent = "Napiš popis jídla nebo vyber fotku.";
      errorBox.classList.remove("hidden");
      return;
    }

    analyzeBusy = true;
    const btn = el("analyzeBtn");
    btn.disabled = true;
    btn.textContent = "Pracuji...";
    closeReviewPanel();
    startAnalyzingAnimation(Boolean(selectedImageFile));

    try {
      const formData = new FormData();
      formData.append("mode", selectedMode);
      if (text) formData.append("text", text);
      if (selectedImageFile) {
        const uploadFile = await compressImageFile(selectedImageFile);
        formData.append("image", uploadFile);
      }

      const res = await api("/api/analyze", { method: "POST", body: formData });
      if (res.model_fallback) {
        const fbName = MODEL_NAMES[res.model] || res.model;
        showToast(`Vyhodnotil další stupeň kaskády: ${fbName} ⚡`);
      }
      openReviewPanel({
        meal_name: res.analysis.meal_name,
        meal_type: res.analysis.meal_type_suggestion,
        items: res.analysis.items,
        assumptions: res.analysis.assumptions || [],
        clarification_question: res.analysis.clarification_question || null,
        interaction_id: res.interaction_id,
        editingMealId: null,
      });
    } catch (err) {
      errorBox.textContent = err.message;
      errorBox.classList.remove("hidden");
    } finally {
      analyzeBusy = false;
      stopAnalyzingAnimation();
      btn.disabled = false;
      btn.textContent = "Analyzovat";
    }
  }

  const NUTRIENT_FIELDS = [
    "kcal",
    "protein_g",
    "carbs_g",
    "sugar_g",
    "fat_g",
    "saturated_fat_g",
    "fiber_g",
    "salt_g",
  ];

  function buildPerGramRates(it) {
    const g = Number(it.estimated_grams) || 0;
    if (g <= 0) return null;
    const rates = {};
    for (const key of NUTRIENT_FIELDS) {
      rates[key] = (Number(it[key]) || 0) / g;
    }
    return rates;
  }

  function openReviewPanel(draft) {
    draftMeal = {
      ...draft,
      items: draft.items.map((it) => ({
        ...it,
        _perGram: buildPerGramRates(it),
      })),
    };

    el("reviewHeading").textContent =
      draft.customHeading ||
      (draft.editingMealId
        ? "Upravit uložené jídlo"
        : "Návrh od Gemini — zkontroluj a ulož");
    el("reviewMealName").value = draftMeal.meal_name;
    el("reviewMealType").value = draftMeal.meal_type;
    if (el("reviewMealDate")) {
      el("reviewMealDate").value = draft.logged_date || currentDate;
    }
    el("reviewFavoriteCheck").checked = false;
    el("reviewFavoriteCheck").parentElement.classList.toggle("hidden", Boolean(draft.editingMealId));
    const hasBarcode = Boolean(draft.barcode && !draft.editingMealId);
    el("barcodeEditTools")?.classList.toggle("hidden", !hasBarcode);
    if (el("updateBarcodeCacheCheck")) el("updateBarcodeCacheCheck").checked = false;
    el("refineWrap").classList.toggle("hidden", !draftMeal.interaction_id);
    el("saveMealBtn").textContent = draft.editingMealId ? "Uložit změny" : "Uložit do deníku";

    const assumptionsEl = el("reviewAssumptions");
    if (draftMeal.assumptions && draftMeal.assumptions.length > 0) {
      assumptionsEl.innerHTML =
        `<strong>Odhadované předpoklady:</strong><ul>` +
        draftMeal.assumptions.map((a) => `<li>${escapeHtml(a)}</li>`).join("") +
        `</ul>`;
      assumptionsEl.classList.remove("hidden");
    } else {
      assumptionsEl.classList.add("hidden");
    }

    const qEl = el("reviewQuestion");
    if (draftMeal.clarification_question) {
      qEl.textContent = `💡 ${draftMeal.clarification_question}`;
      qEl.classList.remove("hidden");
    } else {
      qEl.classList.add("hidden");
    }

    renderReviewItems();
    el("reviewCard").classList.remove("hidden");
    el("reviewCard").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  function renderReviewItems() {
    const list = el("reviewItemsList");
    list.innerHTML = draftMeal.items
      .map(
        (it, idx) => `
      <div class="review-item-row" data-idx="${idx}">
        <div class="review-item-top">
          <input type="text" data-field="name" value="${escapeHtml(it.name)}" placeholder="Název položky" />
          <button type="button" class="icon-btn" data-remove-idx="${idx}" title="Odebrat položku">✕</button>
        </div>
        <div class="review-item-nums">
          <label class="mini-field">
            <span>Gramy</span>
            <input type="number" step="1" min="0" data-field="estimated_grams" value="${Math.round(it.estimated_grams)}" />
          </label>
          <label class="mini-field">
            <span>kcal</span>
            <input type="number" step="1" min="0" data-field="kcal" value="${Math.round(it.kcal)}" />
          </label>
          <label class="mini-field">
            <span>Bílkoviny</span>
            <input type="number" step="0.1" min="0" data-field="protein_g" value="${Number(it.protein_g).toFixed(1)}" />
          </label>
          <label class="mini-field">
            <span>Sacharidy</span>
            <input type="number" step="0.1" min="0" data-field="carbs_g" value="${Number(it.carbs_g).toFixed(1)}" />
          </label>
          <label class="mini-field">
            <span>Tuky</span>
            <input type="number" step="0.1" min="0" data-field="fat_g" value="${Number(it.fat_g).toFixed(1)}" />
          </label>
        </div>
        <div class="review-item-nums-secondary detail-only">
          <label class="mini-field">
            <span>Cukry</span>
            <input type="number" step="0.1" min="0" data-field="sugar_g" value="${Number(it.sugar_g || 0).toFixed(1)}" />
          </label>
          <label class="mini-field">
            <span>Nas. tuky</span>
            <input type="number" step="0.1" min="0" data-field="saturated_fat_g" value="${Number(it.saturated_fat_g || 0).toFixed(1)}" />
          </label>
          <label class="mini-field">
            <span>Vláknina</span>
            <input type="number" step="0.1" min="0" data-field="fiber_g" value="${Number(it.fiber_g || 0).toFixed(1)}" />
          </label>
          <label class="mini-field">
            <span>Sůl (g)</span>
            <input type="number" step="0.1" min="0" data-field="salt_g" value="${Number(it.salt_g || 0).toFixed(2)}" />
          </label>
        </div>
      </div>`
      )
      .join("");

    updateReviewTotals();
  }

  function updateReviewTotals() {
    const sum = (key) => draftMeal.items.reduce((acc, it) => acc + (Number(it[key]) || 0), 0);
    el("reviewTotals").innerHTML = `
      <span>Celkem: ${Math.round(sum("kcal"))} kcal</span>
      <span>B ${sum("protein_g").toFixed(1)} g · S ${sum("carbs_g").toFixed(1)} g <small class="detail-only">(cukry ${sum("sugar_g").toFixed(1)} g)</small> · T ${sum("fat_g").toFixed(1)} g <small class="detail-only">(nas. ${sum("saturated_fat_g").toFixed(1)} g)</small> · Vláknina ${sum("fiber_g").toFixed(1)} g <small class="detail-only">· Sůl ${sum("salt_g").toFixed(1)} g</small></span>
    `;
  }

  function handleReviewItemInput(e) {
    const input = e.target;
    const row = input.closest(".review-item-row");
    if (!row || !draftMeal) return;

    const idx = Number(row.dataset.idx);
    const field = input.dataset.field;
    const item = draftMeal.items[idx];
    if (!item || !field) return;

    if (field === "name") {
      item.name = input.value;
      return;
    }

    const newVal = Math.max(0, parseFloat(input.value) || 0);
    if (field === "estimated_grams") {
      item.estimated_grams = newVal;
      if (item._perGram) {
        item.kcal = round1(item._perGram.kcal * newVal);
        item.protein_g = round1(item._perGram.protein_g * newVal);
        item.carbs_g = round1(item._perGram.carbs_g * newVal);
        item.sugar_g = round1(item._perGram.sugar_g * newVal);
        item.fat_g = round1(item._perGram.fat_g * newVal);
        item.saturated_fat_g = round1(item._perGram.saturated_fat_g * newVal);
        item.fiber_g = round1(item._perGram.fiber_g * newVal);
        item.salt_g = Math.round(item._perGram.salt_g * newVal * 100) / 100;
        // Sync sibling inputs in this row without stealing focus
        row.querySelector('[data-field="kcal"]').value = Math.round(item.kcal);
        row.querySelector('[data-field="protein_g"]').value = item.protein_g.toFixed(1);
        row.querySelector('[data-field="carbs_g"]').value = item.carbs_g.toFixed(1);
        row.querySelector('[data-field="fat_g"]').value = item.fat_g.toFixed(1);
        const sugarEl = row.querySelector('[data-field="sugar_g"]');
        const satFatEl = row.querySelector('[data-field="saturated_fat_g"]');
        const fiberEl = row.querySelector('[data-field="fiber_g"]');
        const saltEl = row.querySelector('[data-field="salt_g"]');
        if (sugarEl) sugarEl.value = item.sugar_g.toFixed(1);
        if (satFatEl) satFatEl.value = item.saturated_fat_g.toFixed(1);
        if (fiberEl) fiberEl.value = item.fiber_g.toFixed(1);
        if (saltEl) saltEl.value = item.salt_g.toFixed(2);
      } else if (newVal > 0) {
        item._perGram = buildPerGramRates(item);
      }
    } else {
      item[field] = newVal;
      if (NUTRIENT_FIELDS.includes(field) && item.estimated_grams > 0) {
        if (!item._perGram) {
          item._perGram = buildPerGramRates(item);
        } else {
          item._perGram[field] = newVal / item.estimated_grams;
        }
      }
    }
    updateReviewTotals();
  }

  function openManualMealReview() {
    openReviewPanel({
      meal_name: "",
      meal_type: suggestMealSlotByTime(),
      logged_date: currentDate,
      items: [
        {
          name: "",
          estimated_grams: 100,
          kcal: 0,
          protein_g: 0,
          carbs_g: 0,
          sugar_g: 0,
          fat_g: 0,
          saturated_fat_g: 0,
          fiber_g: 0,
          salt_g: 0,
          confidence: "high",
        },
      ],
      assumptions: [],
      clarification_question: null,
      interaction_id: null,
      editingMealId: null,
      customHeading: "Nové jídlo — ruční zadání",
    });
    el("reviewMealName")?.focus();
  }

  function scaleDraftMeal(factor) {
    if (!draftMeal || !draftMeal.items.length || !factor || factor <= 0) return;
    for (const item of draftMeal.items) {
      const nextGrams = round1((Number(item.estimated_grams) || 0) * factor);
      item.estimated_grams = nextGrams;
      if (item._perGram) {
        item.kcal = round1(item._perGram.kcal * nextGrams);
        item.protein_g = round1(item._perGram.protein_g * nextGrams);
        item.carbs_g = round1(item._perGram.carbs_g * nextGrams);
        item.sugar_g = round1(item._perGram.sugar_g * nextGrams);
        item.fat_g = round1(item._perGram.fat_g * nextGrams);
        item.saturated_fat_g = round1(item._perGram.saturated_fat_g * nextGrams);
        item.fiber_g = round1(item._perGram.fiber_g * nextGrams);
        item.salt_g = Math.round(item._perGram.salt_g * nextGrams * 100) / 100;
      } else {
        item.kcal = round1((Number(item.kcal) || 0) * factor);
        item.protein_g = round1((Number(item.protein_g) || 0) * factor);
        item.carbs_g = round1((Number(item.carbs_g) || 0) * factor);
        item.sugar_g = round1((Number(item.sugar_g) || 0) * factor);
        item.fat_g = round1((Number(item.fat_g) || 0) * factor);
        item.saturated_fat_g = round1((Number(item.saturated_fat_g) || 0) * factor);
        item.fiber_g = round1((Number(item.fiber_g) || 0) * factor);
        item.salt_g = Math.round((Number(item.salt_g) || 0) * factor * 100) / 100;
      }
    }
    renderReviewItems();
    const label = String(factor).replace(".", ",");
    showToast(`Celé jídlo přepočítáno (${label}×)`);
  }

  function round1(n) {
    return Math.round(n * 10) / 10;
  }

  async function handleRefine() {
    if (!draftMeal || !draftMeal.interaction_id) return;
    const correction = el("refineInput").value.trim();
    if (!correction) return;

    const btn = el("refineBtn");
    btn.disabled = true;
    btn.textContent = "⏳ Upravuji…";

    try {
      const res = await api("/api/refine", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          interaction_id: draftMeal.interaction_id,
          correction_text: correction,
          mode: selectedMode,
        }),
      });
      el("refineInput").value = "";
      openReviewPanel({
        meal_name: res.analysis.meal_name,
        meal_type: res.analysis.meal_type_suggestion,
        items: res.analysis.items,
        assumptions: res.analysis.assumptions || [],
        clarification_question: res.analysis.clarification_question || null,
        interaction_id: res.interaction_id,
        editingMealId: null,
      });
      if (res.model_fallback) {
        const fbName = MODEL_NAMES[res.model] || res.model;
        showToast(`Upraveno přes další stupeň kaskády: ${fbName} ⚡`);
      } else {
        showToast("Návrh upraven přes Gemini ✓");
      }
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
      btn.textContent = "Upravit";
    }
  }

  async function handleSaveMeal() {
    if (!draftMeal || draftMeal.items.length === 0) {
      showToast("Přidej alespoň jednu položku.");
      return;
    }

    const mealName = el("reviewMealName").value.trim() || "Jídlo";
    const mealType = el("reviewMealType").value;
    const mealDate = el("reviewMealDate")?.value || currentDate;
    const cleanItems = draftMeal.items.map((it) => ({
      name: it.name.trim() || "Položka",
      estimated_grams: Number(it.estimated_grams) || 0,
      kcal: Number(it.kcal) || 0,
      protein_g: Number(it.protein_g) || 0,
      carbs_g: Number(it.carbs_g) || 0,
      sugar_g: Number(it.sugar_g) || 0,
      fat_g: Number(it.fat_g) || 0,
      saturated_fat_g: Number(it.saturated_fat_g) || 0,
      fiber_g: Number(it.fiber_g) || 0,
      salt_g: Number(it.salt_g) || 0,
      confidence: it.confidence || "medium",
    }));

    const btn = el("saveMealBtn");
    btn.disabled = true;

    try {
      if (draftMeal.editingMealId) {
        await api(`/api/meals/${draftMeal.editingMealId}`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            logged_date: mealDate,
            meal_type: mealType,
            meal_name: mealName,
            items: cleanItems,
            assumptions: draftMeal.assumptions || [],
          }),
        });
        showToast(mealDate !== currentDate ? `Jídlo přesunuto na ${prettyDate(mealDate)} ✓` : "Jídlo aktualizováno");
      } else {
        const barcodeToUpdate =
          draftMeal.barcode && el("updateBarcodeCacheCheck")?.checked && cleanItems.length > 0
            ? draftMeal.barcode
            : null;
        await api("/api/meals", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            logged_date: mealDate,
            meal_type: mealType,
            meal_name: mealName,
            items: cleanItems,
            assumptions: draftMeal.assumptions || [],
            is_favorite: el("reviewFavoriteCheck").checked,
            interaction_id: draftMeal.interaction_id,
          }),
        });
        let barcodeUpdatedOk = false;
        if (barcodeToUpdate) {
          try {
            await api(`/api/barcode/${encodeURIComponent(barcodeToUpdate)}`, {
              method: "PUT",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                meal_name: mealName,
                item: cleanItems[0],
              }),
            });
            barcodeUpdatedOk = true;
          } catch {
            // non-fatal; meal is already saved
          }
        }
        if (barcodeUpdatedOk) {
          showToast(`Uloženo do deníku i pod EAN ${barcodeToUpdate} ✓`);
        } else if (mealDate !== currentDate) {
          showToast(`Uloženo na ${prettyDate(mealDate)} ✓`);
        } else {
          const mealKcal = cleanItems.reduce((s, it) => s + (Number(it.kcal) || 0), 0);
          const funMsg = getMealEasterEggMessage(mealName, cleanItems, mealKcal);
          if (funMsg) {
            showToast(funMsg, 4200);
          } else {
            showToast("Uloženo do deníku ✓");
          }
        }
        el("mealTextInput").value = "";
        clearSelectedImage();
      }

      closeReviewPanel();
      await loadDay();
      if (currentDayData) checkSniperEasterEgg(currentDayData);
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
    }
  }

  function closeReviewPanel() {
    draftMeal = null;
    el("reviewCard").classList.add("hidden");
  }

  function suggestMealSlotByTime() {
    const h = new Date().getHours();
    if (h < 10) return "breakfast";
    if (h < 11) return "morning_snack";
    if (h < 14) return "lunch";
    if (h < 17) return "afternoon_snack";
    if (h < 21) return "dinner";
    return "evening_snack";
  }

  // --- Barcode Scanner (Native BarcodeDetector + html5-qrcode fallback for iOS Safari) ---

  let barcodeStream = null;
  let barcodeRafId = null;
  let html5QrInstance = null;
  let barcodeBusy = false;

  function loadHtml5QrLib() {
    if (window.Html5Qrcode) return Promise.resolve();
    return new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = "https://cdn.jsdelivr.net/npm/html5-qrcode@2.3.8/html5-qrcode.min.js";
      s.onload = resolve;
      s.onerror = () => reject(new Error("Nepodařilo se načíst knihovnu čtečky."));
      document.head.appendChild(s);
    });
  }

  async function stopBarcodeScanner() {
    if (barcodeRafId) {
      cancelAnimationFrame(barcodeRafId);
      barcodeRafId = null;
    }
    if (barcodeStream) {
      barcodeStream.getTracks().forEach((t) => t.stop());
      barcodeStream = null;
    }
    const video = el("barcodeVideo");
    if (video) video.srcObject = null;

    if (html5QrInstance) {
      try {
        await html5QrInstance.stop();
        html5QrInstance.clear();
      } catch {
        // ignore stop errors
      }
      html5QrInstance = null;
    }
  }

  async function closeBarcodeModal() {
    await stopBarcodeScanner();
    el("barcodeModal")?.classList.add("hidden");
    el("barcodeLabelFallback")?.classList.add("hidden");
    lastMissingBarcode = null;
    barcodeBusy = false;
  }

  async function lookupBarcodeAndOpen(rawCode) {
    const clean = String(rawCode || "").replace(/[\s-]+/g, "");
    if (!/^\d{8,14}$/.test(clean)) {
      el("barcodeStatus").textContent = "Zadej platný čárový kód (8–14 číslic).";
      return;
    }
    if (barcodeBusy) return;
    barcodeBusy = true;
    lastMissingBarcode = null;
    el("barcodeLabelFallback")?.classList.add("hidden");
    el("barcodeStatus").textContent = `⏳ Hledám produkt ${clean} v Open Food Facts...`;
    await stopBarcodeScanner();

    try {
      const res = await api(`/api/barcode/${encodeURIComponent(clean)}`);
      await closeBarcodeModal();
      openReviewPanel({
        meal_name: res.meal_name,
        meal_type: suggestMealSlotByTime(),
        items: [res.item],
        assumptions: res.assumptions || [],
        clarification_question: null,
        interaction_id: null,
        editingMealId: null,
        barcode: res.barcode || clean,
      });
      showToast(res.source === "cache" ? "Načteno z lokální databáze ⚡" : "Produkt načten z Open Food Facts ✓");
    } catch (err) {
      barcodeBusy = false;
      el("barcodeStatus").textContent = err.message;
      // Show label-photo fallback so user can scan the nutrition table and save it under this EAN
      lastMissingBarcode = clean;
      if (el("fallbackEanText")) el("fallbackEanText").textContent = clean;
      if (el("fallbackProductName")) el("fallbackProductName").value = "";
      if (el("fallbackLabelInput")) el("fallbackLabelInput").value = "";
      el("barcodeLabelFallback")?.classList.remove("hidden");
    }
  }

  async function handleFallbackLabelUpload(e) {
    const file = e.target.files?.[0];
    if (!file || !lastMissingBarcode) return;
    const ean = lastMissingBarcode;
    const prodName = el("fallbackProductName")?.value.trim() || "";
    const btn = el("fallbackLabelBtn");
    el("barcodeStatus").textContent = `⏳ Gemini čte nutriční tabulku a ukládá pod EAN ${ean}...`;
    if (btn) btn.style.pointerEvents = "none";

    try {
      const compressed = await compressImageFile(file, 1024, 0.85);
      const fd = new FormData();
      fd.append("image", compressed);
      if (prodName) fd.append("product_name", prodName);
      const res = await api(`/api/barcode/${encodeURIComponent(ean)}/from-label`, {
        method: "POST",
        body: fd,
      });
      await closeBarcodeModal();
      openReviewPanel({
        meal_name: res.meal_name,
        meal_type: suggestMealSlotByTime(),
        items: [res.item],
        assumptions: res.assumptions || [],
        clarification_question: null,
        interaction_id: null,
        editingMealId: null,
        barcode: res.barcode || ean,
      });
      showToast(`Uloženo pod EAN ${ean} pro příští sken ✓`);
    } catch (err) {
      el("barcodeStatus").textContent = err.message;
    } finally {
      if (btn) btn.style.pointerEvents = "";
      e.target.value = "";
    }
  }

  async function openBarcodeLabelRescan(code, currentMealName = "") {
    if (!code) return;
    closeReviewPanel();
    await stopBarcodeScanner();
    barcodeBusy = false;
    lastMissingBarcode = code;
    el("barcodeModal")?.classList.remove("hidden");
    el("scannerBox")?.classList.add("hidden");
    if (el("manualBarcodeInput")) el("manualBarcodeInput").value = code;
    if (el("fallbackEanText")) el("fallbackEanText").textContent = code;
    if (el("fallbackProductName")) el("fallbackProductName").value = currentMealName || "";
    if (el("fallbackLabelInput")) el("fallbackLabelInput").value = "";
    if (el("fallbackLabelGalleryInput")) el("fallbackLabelGalleryInput").value = "";
    el("barcodeStatus").textContent = `Vyfoť nutriční tabulku — nové hodnoty přepíšou uložený záznam pro EAN ${code}.`;
    el("barcodeLabelFallback")?.classList.remove("hidden");
  }

  async function openBarcodeModal() {
    el("barcodeModal")?.classList.remove("hidden");
    el("scannerBox")?.classList.remove("hidden");
    el("barcodeLabelFallback")?.classList.add("hidden");
    el("manualBarcodeInput").value = "";
    el("barcodeStatus").textContent = "Spouštím kameru...";
    barcodeBusy = false;

    const video = el("barcodeVideo");
    const qrMount = el("html5QrMount");
    const reticle = el("scannerReticle");

    // 1. Prefer native BarcodeDetector (Android Chrome / Edge)
    if ("BarcodeDetector" in window && navigator.mediaDevices?.getUserMedia) {
      try {
        video.classList.remove("hidden");
        reticle.classList.remove("hidden");
        qrMount.classList.add("hidden");
        const detector = new window.BarcodeDetector({
          formats: ["ean_13", "ean_8", "upc_a", "upc_e", "code_128"],
        });
        barcodeStream = await navigator.mediaDevices.getUserMedia({
          video: { facingMode: { ideal: "environment" } },
          audio: false,
        });
        video.srcObject = barcodeStream;
        await video.play();
        el("barcodeStatus").textContent = "Namiř kameru na čárový kód (EAN) na obalu.";

        const scanLoop = async () => {
          if (!barcodeStream || barcodeBusy) return;
          try {
            const codes = await detector.detect(video);
            if (codes.length > 0 && codes[0].rawValue) {
              await lookupBarcodeAndOpen(codes[0].rawValue);
              return;
            }
          } catch {
            // ignore single-frame detection errors
          }
          barcodeRafId = requestAnimationFrame(scanLoop);
        };
        barcodeRafId = requestAnimationFrame(scanLoop);
        return;
      } catch {
        await stopBarcodeScanner();
      }
    }

    // 2. Fallback for iOS Safari / Firefox via html5-qrcode
    if (navigator.mediaDevices?.getUserMedia) {
      try {
        video.classList.add("hidden");
        reticle.classList.add("hidden");
        qrMount.classList.remove("hidden");
        await loadHtml5QrLib();
        html5QrInstance = new window.Html5Qrcode("html5QrMount");
        await html5QrInstance.start(
          { facingMode: "environment" },
          { fps: 10, qrbox: { width: 250, height: 140 } },
          (decodedText) => {
            if (!barcodeBusy) lookupBarcodeAndOpen(decodedText);
          },
          () => {}
        );
        el("barcodeStatus").textContent = "Namiř kameru na čárový kód (EAN) na obalu.";
        return;
      } catch {
        await stopBarcodeScanner();
      }
    }

    // 3. No camera available (e.g. desktop without webcam)
    video.classList.add("hidden");
    reticle.classList.add("hidden");
    qrMount.classList.add("hidden");
    el("barcodeStatus").textContent = "Kamera není dostupná — zadej EAN kód ručně níže.";
    el("manualBarcodeInput")?.focus();
  }

  // --- Voice Input (Web Speech API, Czech — shared by Diary & AI Coach) ---

  let speechRecognition = null;
  let activeVoiceTarget = null; // null | 'diary' | 'coach'
  let voiceBaseText = "";

  const MIC_ICON_SVG = `<svg class="ico" viewBox="0 0 24 24"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3M9 21h6"/></svg>`;
  const STOP_ICON_SVG = `<svg class="ico" viewBox="0 0 24 24"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>`;

  function resizeCoachTextarea() {
    const ta = el("coachInput");
    if (!ta) return;
    const minH = window.innerWidth <= 560 ? 38 : 42;
    ta.style.height = `${minH}px`;
    const nextH = Math.min(ta.scrollHeight, 120);
    ta.style.height = `${Math.max(minH, nextH)}px`;
    ta.style.overflowY = ta.scrollHeight > 120 ? "auto" : "hidden";
  }

  function setVoiceButtonState(target, recording) {
    activeVoiceTarget = recording ? target : null;
    const diaryBtn = el("voiceInputBtn");
    if (diaryBtn) {
      const onDiary = recording && target === "diary";
      diaryBtn.classList.toggle("btn-recording", onDiary);
      diaryBtn.innerHTML = onDiary ? `${STOP_ICON_SVG} Poslouchám` : `${MIC_ICON_SVG} Hlas`;
    }
    const coachBtn = el("coachVoiceBtn");
    if (coachBtn) {
      const onCoach = recording && target === "coach";
      coachBtn.classList.toggle("btn-recording", onCoach);
      coachBtn.innerHTML = onCoach ? STOP_ICON_SVG : MIC_ICON_SVG;
      coachBtn.title = onCoach ? "Zastavit diktování" : "Diktovat hlasem (čeština)";
      coachBtn.setAttribute("aria-label", coachBtn.title);
    }
  }

  function stopVoiceInput() {
    if (speechRecognition) {
      try {
        speechRecognition.stop();
      } catch {
        // ignore
      }
      speechRecognition = null;
    }
    setVoiceButtonState(null, false);
  }

  function toggleVoiceInput(target = "diary") {
    const chosen = target === "coach" ? "coach" : "diary";
    if (activeVoiceTarget === chosen) {
      stopVoiceInput();
      return;
    }
    if (activeVoiceTarget) {
      stopVoiceInput();
    }

    const SpeechRecognitionCtor = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!SpeechRecognitionCtor) {
      showToast("Prohlížeč nepodporuje hlasový vstup (zkus Chrome nebo Safari).");
      return;
    }

    const textarea = chosen === "coach" ? el("coachInput") : el("mealTextInput");
    if (!textarea) return;
    voiceBaseText = textarea.value.trim();

    const recognition = new SpeechRecognitionCtor();
    recognition.lang = "cs-CZ";
    recognition.interimResults = true;
    recognition.continuous = false;
    recognition.maxAlternatives = 1;

    recognition.onstart = () => {
      setVoiceButtonState(chosen, true);
    };

    recognition.onresult = (event) => {
      let transcript = "";
      for (let i = 0; i < event.results.length; i++) {
        transcript += event.results[i][0].transcript;
      }
      const cleanTranscript = transcript.trim();
      textarea.value = voiceBaseText
        ? `${voiceBaseText} ${cleanTranscript}`.trim()
        : cleanTranscript;
      if (chosen === "coach") resizeCoachTextarea();
    };

    recognition.onerror = (event) => {
      if (event.error === "not-allowed") {
        showToast("Přístup k mikrofonu byl zamítnut.");
      } else if (event.error !== "no-speech" && event.error !== "aborted") {
        showToast(`Chyba mikrofonu: ${event.error}`);
      }
      stopVoiceInput();
    };

    recognition.onend = () => {
      speechRecognition = null;
      setVoiceButtonState(null, false);
      textarea.focus();
    };

    speechRecognition = recognition;
    try {
      recognition.start();
    } catch {
      stopVoiceInput();
      showToast("Nepodařilo se spustit mikrofon.");
    }
  }

  // --- Image Preview, Clipboard Paste & Drag-and-Drop ---

  function setSelectedImageFile(file, sourceLabel = "") {
    if (!file || !file.type.startsWith("image/")) return false;
    const ext = (file.type.split("/")[1] || "png").replace(/[^a-z0-9]/gi, "") || "png";
    const safeName = file.name && file.name.trim() ? file.name : `clipboard-image.${ext}`;
    selectedImageFile = new File([file], safeName, { type: file.type });

    const reader = new FileReader();
    reader.onload = () => {
      el("imagePreview").src = reader.result;
      el("imagePreviewWrap").classList.remove("hidden");
    };
    reader.readAsDataURL(selectedImageFile);
    if (sourceLabel) showToast(sourceLabel);
    return true;
  }

  function handleImageSelect(e) {
    const file = e.target.files?.[0];
    if (!file) return;
    setSelectedImageFile(file);
  }

  function setCoachImageFile(file, sourceLabel = "") {
    if (!file || !file.type.startsWith("image/")) return false;
    const ext = (file.type.split("/")[1] || "png").replace(/[^a-z0-9]/gi, "") || "png";
    const safeName = file.name && file.name.trim() ? file.name : `coach-clipboard.${ext}`;
    coachImageFile = new File([file], safeName, { type: file.type });

    const reader = new FileReader();
    reader.onload = () => {
      if (el("coachImagePreview")) el("coachImagePreview").src = reader.result;
      el("coachImagePreviewWrap")?.classList.remove("hidden");
    };
    reader.readAsDataURL(coachImageFile);
    if (sourceLabel) showToast(sourceLabel);
    return true;
  }

  function handlePaste(e) {
    const diaryActive = el("tab-diary")?.classList.contains("active");
    const coachActive = el("tab-coach")?.classList.contains("active");
    if (!diaryActive && !coachActive) return;

    const items = e.clipboardData?.items;
    if (!items) return;

    for (const item of items) {
      if (item.type && item.type.startsWith("image/")) {
        const file = item.getAsFile();
        if (!file) continue;
        const ok = coachActive
          ? setCoachImageFile(file, "Obrázek vložen ke kouči 📷")
          : setSelectedImageFile(file, "Obrázek vložen ze schránky 📷");
        if (ok) {
          e.preventDefault();
          return;
        }
      }
    }
  }

  function clearSelectedImage() {
    selectedImageFile = null;
    if (el("mealImageInput")) el("mealImageInput").value = "";
    if (el("mealCameraInput")) el("mealCameraInput").value = "";
    el("imagePreview").src = "";
    el("imagePreviewWrap").classList.add("hidden");
  }

  function closePhotoMenu() {
    el("photoPickerMenu")?.classList.add("hidden");
    el("photoPickerBtn")?.setAttribute("aria-expanded", "false");
    el("coachPhotoPickerMenu")?.classList.add("hidden");
    el("coachPhotoPickerBtn")?.setAttribute("aria-expanded", "false");
  }

  // --- Meal List Actions ---

  async function handleMealsClick(e) {
    const slotBtn = e.target.closest("[data-toggle-slot]");
    if (slotBtn) {
      const key = slotBtn.dataset.toggleSlot;
      if (collapsedSlots.has(key)) collapsedSlots.delete(key);
      else collapsedSlots.add(key);
      if (currentDayData) renderMealSlots(currentDayData.meals);
      return;
    }

    const mealBtn = e.target.closest("[data-toggle-meal]");
    if (mealBtn) {
      const id = Number(mealBtn.dataset.toggleMeal);
      if (expandedMealIds.has(id)) expandedMealIds.delete(id);
      else expandedMealIds.add(id);
      if (currentDayData) renderMealSlots(currentDayData.meals);
      return;
    }

    const btn = e.target.closest("[data-action]");
    if (!btn) return;
    const action = btn.dataset.action;
    const id = Number(btn.dataset.id);

    if (action === "delete") {
      if (!confirm("Opravdu smazat toto jídlo?")) return;
      try {
        await api(`/api/meals/${id}`, { method: "DELETE" });
        showToast("Smazáno");
        await loadDay();
      } catch (err) {
        showToast(err.message);
      }
    } else if (action === "fav") {
      try {
        const updated = await api(`/api/meals/${id}/favorite`, { method: "POST" });
        showToast(updated.is_favorite ? "Přidáno do oblíbených ★" : "Odebráno z oblíbených");
        await loadDay();
      } catch (err) {
        showToast(err.message);
      }
    } else if (action === "edit") {
      const meal = currentDayData?.meals.find((m) => m.id === id);
      if (!meal) return;
      openReviewPanel({
        meal_name: meal.meal_name,
        meal_type: meal.meal_type,
        logged_date: meal.logged_date || currentDate,
        items: meal.items,
        assumptions: meal.assumptions || [],
        clarification_question: null,
        interaction_id: null,
        editingMealId: meal.id,
      });
    }
  }

  // --- Favorites & Recent ---

  async function loadFavoritesAndRecent() {
    try {
      const [favs, recent] = await Promise.all([api("/api/favorites"), api("/api/recent?limit=30")]);
      savedFavoritesCache = favs.items || [];
      savedRecentCache = recent.items || [];
      filterFavoritesAndRecent(el("topbarSearchInput")?.value || "");
    } catch (err) {
      showToast(err.message);
    }
  }

  function filterFavoritesAndRecent(rawQuery) {
    const q = normalizeSearchText(rawQuery);
    const matches = (m) => {
      if (!q) return true;
      const itemsText = (m.items || []).map((it) => it.name).join(" ");
      return normalizeSearchText(`${m.meal_name} ${itemsText}`).includes(q);
    };
    const filteredFavs = savedFavoritesCache.filter(matches);
    const filteredRecent = savedRecentCache.filter(matches);

    renderSavedList(
      "favoritesList",
      filteredFavs,
      q
        ? "Žádné oblíbené jídlo neodpovídá hledání."
        : "Zatím nemáš žádná oblíbená jídla. Klikni na ★ u libovolného jídla v deníku."
    );
    renderSavedList(
      "recentList",
      filteredRecent,
      q ? "Žádné nedávné jídlo neodpovídá hledání." : "Zatím žádná nedávná jídla."
    );
  }

  function renderSavedList(targetId, items, emptyText) {
    const container = el(targetId);
    if (!items.length) {
      container.innerHTML = `<p class="muted small">${emptyText}</p>`;
      return;
    }
    const isFavList = targetId === "favoritesList";
    container.innerHTML = items
      .map(
        (m) => `
      <div class="saved-row">
        <div class="saved-row-main">
          <div class="meal-entry-title">${escapeHtml(m.meal_name)}</div>
          <div class="meal-entry-macros">
            ${SLOT_LABELS[m.meal_type] || ""} · <strong>${Math.round(m.total_kcal)} kcal</strong> ·
            B ${m.total_protein_g.toFixed(0)}g · S ${m.total_carbs_g.toFixed(0)}g · T ${m.total_fat_g.toFixed(0)}g
          </div>
        </div>
        <div class="saved-row-actions">
          ${
            isFavList
              ? `<button type="button" class="icon-btn fav-active" data-unfav-id="${m.id}" title="Odebrat z oblíbených">★</button>`
              : ""
          }
          <button type="button" class="icon-btn" data-edit-relog-id="${m.id}" title="Upravit porci nebo chod před přidáním">✎</button>
          <button type="button" class="btn btn-primary btn-sm" data-relog-id="${m.id}">+ Přidat</button>
        </div>
      </div>`
      )
      .join("");
  }

  async function handleRelogClick(e) {
    const unfavBtn = e.target.closest("[data-unfav-id]");
    if (unfavBtn) {
      const id = Number(unfavBtn.dataset.unfavId);
      unfavBtn.disabled = true;
      try {
        await api(`/api/meals/${id}/favorite`, { method: "POST" });
        showToast("Odebráno z oblíbených");
        await Promise.all([loadFavoritesAndRecent(), loadDay()]);
      } catch (err) {
        showToast(err.message);
        unfavBtn.disabled = false;
      }
      return;
    }

    const editRelogBtn = e.target.closest("[data-edit-relog-id]");
    if (editRelogBtn) {
      const id = Number(editRelogBtn.dataset.editRelogId);
      const meal =
        savedFavoritesCache.find((m) => m.id === id) ||
        savedRecentCache.find((m) => m.id === id);
      if (!meal) return;
      switchTab("diary");
      openReviewPanel({
        meal_name: meal.meal_name,
        meal_type: suggestMealSlotByTime(),
        logged_date: currentDate,
        items: meal.items,
        assumptions: meal.assumptions || [],
        clarification_question: null,
        interaction_id: null,
        editingMealId: null,
        customHeading: "Přidat uložené jídlo — uprav chod nebo porci",
      });
      return;
    }

    const btn = e.target.closest("[data-relog-id]");
    if (!btn) return;
    const id = Number(btn.dataset.relogId);
    btn.disabled = true;
    try {
      await api(`/api/meals/${id}/relog`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ target_date: currentDate }),
      });
      showToast(`Přidáno do dne (${prettyDate(currentDate)}) ✓`);
      await loadDay();
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
    }
  }

  // --- Weekly Stats ---

  async function loadWeeklyStats() {
    try {
      const stats = await api(`/api/stats/week?end_date=${currentDate}`);
      const avgP = Math.round(stats.average_protein_g || 0);
      el("weekAvgBadge").textContent = `Průměr: ${Math.round(stats.average_kcal)} kcal · ${avgP} g B`;
      const maxKcal = Math.max(
        stats.goals.daily_kcal * 1.15,
        ...stats.days.map((d) => Math.max(d.kcal, (d.goal_kcal || stats.goals.daily_kcal) * 1.05)),
        1
      );

      el("weekChart").innerHTML = stats.days
        .map((d) => {
          const dayGoal = d.goal_kcal || stats.goals.daily_kcal;
          const pct = Math.min((d.kcal / maxKcal) * 100, 100);
          const over = d.kcal > dayGoal;
          const [y, m, day] = d.logged_date.split("-").map(Number);
          const label = new Date(y, m - 1, day).toLocaleDateString("cs-CZ", { weekday: "short" });
          const modeHint = d.day_mode === "training" ? " (Trénink)" : "";
          return `
            <div class="bar-col" data-jump-date="${d.logged_date}" title="${d.logged_date}${modeHint} — cíl ${Math.round(dayGoal)} kcal (klikni pro otevření dne)">
              <div class="bar-val">${d.kcal > 0 ? Math.round(d.kcal) : "–"}</div>
              <div class="bar-track">
                <div class="bar-fill ${over ? "over" : ""}" style="height:${pct}%"></div>
              </div>
              <div class="bar-day">${label}${d.day_mode === "training" ? "·🏋️" : ""}</div>
            </div>`;
        })
        .join("");

      el("weekTable").innerHTML = [...stats.days]
        .reverse()
        .map((d) => {
          const modeBadge = d.day_mode === "training" ? `<span class="day-mode-badge" title="Tréninkový den (cíl ${Math.round(d.goal_kcal || stats.goals.daily_kcal)} kcal)">🏋️</span>` : "";
          return `
          <div class="week-table-row" data-jump-date="${d.logged_date}" title="Klikni pro otevření dne ${d.logged_date}">
            <span>${prettyDate(d.logged_date)} (${d.logged_date})${modeBadge}</span>
            <span><strong>${Math.round(d.kcal)} kcal</strong> · B ${Math.round(d.protein_g)}g · S ${Math.round(d.carbs_g)}g · T ${Math.round(d.fat_g)}g</span>
          </div>`;
        })
        .join("");
    } catch (err) {
      showToast(err.message);
    }
  }

  // --- Weight Tracking & SVG Chart (with 7-day moving average) ---

  async function loadWeightHistory() {
    try {
      const data = await api(`/api/weight?end_date=${currentDate}&days=30`);
      renderWeightSection(data);
    } catch (err) {
      showToast(err.message);
    }
  }

  function renderWeightSection(data) {
    const entries = data.entries || [];
    el("weightLatestVal").textContent = data.latest ? `${data.latest.weight_kg.toFixed(1)} kg` : "—";
    el("weightMa7Val").textContent = data.latest ? `${data.latest.ma7_kg.toFixed(1)} kg` : "—";
    if (data.delta_kg !== null && data.delta_kg !== undefined) {
      const sign = data.delta_kg > 0 ? "+" : "";
      el("weightDeltaBadge").textContent = `${sign}${data.delta_kg.toFixed(1)} kg`;
    } else {
      el("weightDeltaBadge").textContent = "—";
    }

    const todayEntry = entries.find((e) => e.logged_date === currentDate);
    el("weightInput").value = todayEntry ? todayEntry.weight_kg.toFixed(1) : "";

    const wrap = el("weightChartWrap");
    const legend = el("weightLegend");
    const tdeeBox = el("adaptiveTdeeBox");
    const recentEl = el("weightRecentList");

    if (tdeeBox) {
      const t = data.adaptive_tdee;
      if (t && t.estimated_tdee_kcal) {
        const sign = t.kg_per_week > 0 ? "+" : "";
        tdeeBox.innerHTML =
          `📊 <strong>Adaptivní odhad udržování (~${t.span_days} dní):</strong> ` +
          `průměrný příjem <strong>${Math.round(t.avg_intake_kcal)} kcal</strong> · ` +
          `trend váhy <strong>${sign}${t.kg_per_week.toFixed(2)} kg/týden</strong> → ` +
          `reálné TDEE cca <strong>${Math.round(t.estimated_tdee_kcal)} kcal/den</strong>`;
        tdeeBox.classList.remove("hidden");
      } else {
        tdeeBox.classList.add("hidden");
        tdeeBox.innerHTML = "";
      }
    }

    if (entries.length === 0) {
      wrap.innerHTML = `<p class="muted small">Zatím nemáš žádný záznam váhy. Zapiš první ranní váhu výše.</p>`;
      legend.classList.add("hidden");
      recentEl.innerHTML = "";
      return;
    }

    legend.classList.remove("hidden");

    // Build responsive SVG chart
    const W = 540;
    const H = 170;
    const padL = 42;
    const padR = 14;
    const padT = 14;
    const padB = 24;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    const allVals = entries.flatMap((e) => [e.weight_kg, e.ma7_kg]);
    let minY = Math.min(...allVals);
    let maxY = Math.max(...allVals);
    if (maxY - minY < 1.0) {
      minY -= 0.5;
      maxY += 0.5;
    } else {
      const margin = (maxY - minY) * 0.15;
      minY -= margin;
      maxY += margin;
    }

    const xFor = (i) =>
      entries.length === 1 ? padL + plotW / 2 : padL + (i / (entries.length - 1)) * plotW;
    const yFor = (v) => padT + ((maxY - v) / (maxY - minY)) * plotH;

    const dailyPoints = entries.map((e, i) => `${xFor(i).toFixed(1)},${yFor(e.weight_kg).toFixed(1)}`).join(" ");
    const ma7Points = entries.map((e, i) => `${xFor(i).toFixed(1)},${yFor(e.ma7_kg).toFixed(1)}`).join(" ");

    const midY = (minY + maxY) / 2;
    const gridLines = [maxY, midY, minY]
      .map((val) => {
        const y = yFor(val).toFixed(1);
        return `
          <line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="rgba(120,113,108,0.22)" stroke-dasharray="3 3" />
          <text x="${padL - 6}" y="${Number(y) + 4}" text-anchor="end" fill="#78716c" font-size="11">${val.toFixed(1)}</text>
        `;
      })
      .join("");

    const dots = entries
      .map(
        (e, i) =>
          `<circle cx="${xFor(i).toFixed(1)}" cy="${yFor(e.weight_kg).toFixed(1)}" r="3.5" fill="#3b6e8c"><title>${e.logged_date}: ${e.weight_kg} kg (7d průměr: ${e.ma7_kg} kg)</title></circle>`
      )
      .join("");

    const firstLabel = entries[0].logged_date.slice(5);
    const lastLabel = entries[entries.length - 1].logged_date.slice(5);

    wrap.innerHTML = `
      <svg class="weight-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">
        ${gridLines}
        ${entries.length > 1 ? `<polyline fill="none" stroke="rgba(59,110,140,0.48)" stroke-width="1.8" points="${dailyPoints}" />` : ""}
        ${entries.length > 1 ? `<polyline fill="none" stroke="#4a7c59" stroke-width="2.8" stroke-linecap="round" stroke-linejoin="round" points="${ma7Points}" />` : ""}
        ${dots}
        <text x="${padL}" y="${H - 5}" fill="#78716c" font-size="10">${firstLabel}</text>
        <text x="${W - padR}" y="${H - 5}" text-anchor="end" fill="#78716c" font-size="10">${lastLabel}</text>
      </svg>`;

    recentEl.innerHTML = [...entries]
      .reverse()
      .slice(0, 6)
      .map(
        (e) => `
        <div class="week-table-row">
          <span>${prettyDate(e.logged_date)} (${e.logged_date})</span>
          <span>
            <strong>${e.weight_kg.toFixed(1)} kg</strong>
            <span class="muted"> · 7d: ${e.ma7_kg.toFixed(1)} kg</span>
            <button type="button" class="icon-btn" style="display:inline-grid;width:24px;height:24px;font-size:0.8rem;" data-del-weight="${e.logged_date}" title="Smazat">✕</button>
          </span>
        </div>`
      )
      .join("");
  }

  async function handleWeightSubmit(e) {
    e.preventDefault();
    const val = parseFloat(el("weightInput").value);
    if (!val || val < 25 || val > 300) return;
    const btn = el("saveWeightBtn");
    btn.disabled = true;
    try {
      await api(`/api/weight/${currentDate}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ weight_kg: val }),
      });
      showToast(`Váha ${val.toFixed(1)} kg uložena ✓`);
      await loadWeightHistory();
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
    }
  }

  // --- Goals & TDEE Calculator ---

  function fillGoalsInputs(g) {
    el("goalKcal").value = Math.round(g.daily_kcal);
    el("goalProtein").value = Math.round(g.protein_g);
    el("goalCarbs").value = Math.round(g.carbs_g);
    el("goalSugar").value = Math.round(g.sugar_g ?? 50);
    el("goalFat").value = Math.round(g.fat_g);
    el("goalSatFat").value = Math.round(g.saturated_fat_g ?? 20);
    el("goalFiber").value = Math.round(g.fiber_g);
    el("goalSalt").value = Number(g.salt_g ?? 5).toFixed(1);
  }

  function setActiveGoalPreset(preset) {
    activeGoalPreset = preset === "training" ? "training" : "rest";
    document.querySelectorAll("[data-goal-preset]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.goalPreset === activeGoalPreset);
    });
    if (goalPresetsCache && goalPresetsCache[activeGoalPreset]) {
      fillGoalsInputs(goalPresetsCache[activeGoalPreset]);
    }
  }

  async function loadGoalsForm() {
    try {
      const data = await api("/api/goals");
      goalPresetsCache = data.presets || { rest: data, training: data };
      setActiveGoalPreset(activeGoalPreset);
    } catch (err) {
      showToast(err.message);
    }
  }

  async function handleSaveGoals(e) {
    e.preventDefault();
    try {
      const res = await api(`/api/goals?preset=${activeGoalPreset}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          daily_kcal: Number(el("goalKcal").value),
          protein_g: Number(el("goalProtein").value),
          carbs_g: Number(el("goalCarbs").value),
          sugar_g: Number(el("goalSugar").value),
          fat_g: Number(el("goalFat").value),
          saturated_fat_g: Number(el("goalSatFat").value),
          fiber_g: Number(el("goalFiber").value),
          salt_g: Number(el("goalSalt").value),
        }),
      });
      if (res.presets) goalPresetsCache = res.presets;
      const msg = el("goalsSavedMsg");
      msg.textContent =
        activeGoalPreset === "training" ? "Tréninkové cíle uloženy ✓" : "Cíle pro volný den uloženy ✓";
      msg.classList.remove("hidden");
      setTimeout(() => msg.classList.add("hidden"), 2200);
      await loadDay();
    } catch (err) {
      showToast(err.message);
    }
  }

  async function calculateTdee() {
    const sex = el("calcSex").value;
    const age = Number(el("calcAge").value) || 28;
    const height = Number(el("calcHeight").value) || 180;
    const weight = Number(el("calcWeight").value) || 80;
    const activity = Number(el("calcActivity").value) || 1.55;
    const delta = Number(el("calcGoalMode").value) || 0;

    // Mifflin-St Jeor equation
    const bmr = 10 * weight + 6.25 * height - 5 * age + (sex === "male" ? 5 : -161);
    const targetKcal = Math.max(1200, Math.round((bmr * activity + delta) / 10) * 10);

    // Balanced macro split: ~1.8g protein/kg, ~28% fat, rest carbs
    const protein = Math.round(weight * 1.8);
    const fat = Math.round((targetKcal * 0.28) / 9);
    const satFat = Math.round((targetKcal * 0.1) / 9); // <=10% kcal from saturated fat
    const carbs = Math.max(50, Math.round((targetKcal - protein * 4 - fat * 9) / 4));
    const sugar = Math.round((targetKcal * 0.1) / 4); // <=10% kcal from sugars
    const fiber = Math.round((targetKcal / 1000) * 14);

    el("goalKcal").value = targetKcal;
    el("goalProtein").value = protein;
    el("goalCarbs").value = carbs;
    el("goalSugar").value = sugar;
    el("goalFat").value = fat;
    el("goalSatFat").value = satFat;
    el("goalFiber").value = fiber;
    el("goalSalt").value = "5.0";

    // Persist TDEE calculator inputs on the user's account so they stay synced across devices
    try {
      const res = await api("/api/account/preferences", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          tdee_profile: {
            sex,
            age,
            height_cm: height,
            weight_kg: weight,
            activity: el("calcActivity").value,
            goal_delta: el("calcGoalMode").value,
          },
        }),
      });
      currentUser = res.user;
    } catch {
      // non-fatal
    }
    showToast(`Spočítáno: ${targetKcal} kcal (parametry uloženy) — klikni na Uložit cíle`);
  }

  // --- PWA Install Button (Profile tab) ---

  function isStandalonePwa() {
    return (
      window.matchMedia("(display-mode: standalone)").matches ||
      window.navigator.standalone === true
    );
  }

  function updateInstallUI() {
    const btn = el("installAppBtn");
    const badge = el("installedBadge");
    const help = el("installHelpText");
    if (!btn || !help) return;

    if (isStandalonePwa()) {
      badge?.classList.remove("hidden");
      btn.classList.add("hidden");
      help.textContent = "Aplikace běží nainstalovaná na ploše telefonu.";
      return;
    }

    badge?.classList.add("hidden");
    btn.classList.remove("hidden");

    const isIos = /iphone|ipad|ipod/i.test(navigator.userAgent);
    if (deferredInstallPrompt) {
      btn.textContent = "📲 Nainstalovat aplikaci";
      help.textContent = "Klikni na tlačítko níže pro okamžitou instalaci aplikace na plochu.";
    } else if (isIos) {
      btn.textContent = "📲 Jak nainstalovat na iPhone";
      help.textContent = "V Safari klepni na tlačítko Sdílet (čtvereček se šipkou nahoru) a vyber „Přidat na plochu“.";
    } else {
      btn.textContent = "📲 Nainstalovat / Přidat na plochu";
      help.textContent = "Pokud se dialog neotevře přímo, použij v prohlížeči menu ⋮ → „Nainstalovat aplikaci“ nebo „Přidat na plochu“.";
    }
  }

  async function handleInstallClick() {
    if (deferredInstallPrompt) {
      deferredInstallPrompt.prompt();
      const choice = await deferredInstallPrompt.userChoice.catch(() => null);
      deferredInstallPrompt = null;
      if (choice?.outcome === "accepted") {
        showToast("Instalace spuštěna 📲");
      }
      updateInstallUI();
      return;
    }

    const isIos = /iphone|ipad|ipod/i.test(navigator.userAgent);
    if (isIos) {
      showToast("V Safari: Sdílet ⬆ → Přidat na plochu");
    } else {
      showToast("V menu prohlížeče ⋮ vyber „Nainstalovat aplikaci“ nebo „Přidat na plochu“");
    }
  }

  window.addEventListener("beforeinstallprompt", (e) => {
    e.preventDefault();
    deferredInstallPrompt = e;
    updateInstallUI();
  });

  window.addEventListener("appinstalled", () => {
    deferredInstallPrompt = null;
    updateInstallUI();
    showToast("Kalorie AI nainstalována ✓");
  });

  async function handleImportJson(e) {
    const file = e.target.files?.[0];
    if (!file) return;
    const replace = Boolean(el("importReplaceCheck")?.checked);
    if (replace && !confirm("Opravdu přepsat všechna tvoje stávající data touto zálohou?")) {
      e.target.value = "";
      return;
    }

    const btn = el("importJsonBtn");
    if (btn) btn.style.pointerEvents = "none";
    try {
      const fd = new FormData();
      fd.append("file", file);
      fd.append("replace", replace ? "true" : "false");
      const res = await api("/api/import", { method: "POST", body: fd });
      showToast(
        `Import hotov: ${res.meals_imported} jídel, ${res.weights_imported} vah, ${res.habits_imported} dní návyků ✓`
      );
      await Promise.all([loadDay(), loadGoalsForm()]);
    } catch (err) {
      showToast(err.message);
    } finally {
      if (btn) btn.style.pointerEvents = "";
      e.target.value = "";
    }
  }

  function normalizeSearchText(str) {
    return String(str || "")
      .toLowerCase()
      .normalize("NFD")
      .replace(/[\u0300-\u036f]/g, "")
      .trim();
  }

  function filterSettings(rawQuery) {
    const q = normalizeSearchText(rawQuery);
    const groups = document.querySelectorAll(".settings-group");
    let anyVisible = false;

    groups.forEach((group) => {
      if (!q) {
        group.classList.remove("hidden");
        group.querySelectorAll(".settings-subblock").forEach((sb) => sb.classList.remove("hidden"));
        anyVisible = true;
        return;
      }

      const groupHaystack = normalizeSearchText(
        `${group.dataset.search || ""} ${group.querySelector(".settings-summary")?.textContent || ""}`
      );
      const subblocks = Array.from(group.querySelectorAll(".settings-subblock"));
      let matchedSub = false;

      subblocks.forEach((sb) => {
        const sbHaystack = normalizeSearchText(`${sb.dataset.search || ""} ${sb.textContent || ""}`);
        const hit = sbHaystack.includes(q);
        sb.classList.toggle("hidden", !hit);
        if (hit) matchedSub = true;
      });

      const groupMatch = matchedSub || groupHaystack.includes(q);
      if (groupMatch && !matchedSub) {
        subblocks.forEach((sb) => sb.classList.remove("hidden"));
      }
      group.classList.toggle("hidden", !groupMatch);
      if (groupMatch) {
        group.open = true;
        anyVisible = true;
      }
    });

    el("settingsEmptySearch")?.classList.toggle("hidden", anyVisible);
  }

  // --- AI Coach Multi-turn Chat ---

  function renderSimpleMarkdown(text) {
    const safe = escapeHtml(text);
    const lines = safe.split(/\r?\n/);
    let html = "";
    let inList = false;

    const formatInline = (s) => s.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");

    for (const rawLine of lines) {
      const line = rawLine.trim();
      if (/^---+$/.test(line)) {
        if (inList) {
          html += "</ul>";
          inList = false;
        }
        html += `<hr style="border:none;border-top:1px solid var(--border);margin:8px 0;" />`;
      } else if (/^#{1,3}\s+/.test(line)) {
        if (inList) {
          html += "</ul>";
          inList = false;
        }
        html += `<p style="font-weight:700;margin-top:8px;">${formatInline(line.replace(/^#{1,3}\s+/, ""))}</p>`;
      } else if (/^[-*•]\s+/.test(line)) {
        if (!inList) {
          html += "<ul>";
          inList = true;
        }
        html += `<li>${formatInline(line.replace(/^[-*•]\s+/, ""))}</li>`;
      } else {
        if (inList) {
          html += "</ul>";
          inList = false;
        }
        if (line) {
          html += `<p>${formatInline(line)}</p>`;
        }
      }
    }
    if (inList) html += "</ul>";
    return html || `<p>${formatInline(safe)}</p>`;
  }

  const VALID_MEAL_TYPES = new Set(MEAL_SLOTS.map((s) => s.key));

  function normalizeCoachSuggestedMeal(raw) {
    if (!raw || typeof raw !== "object") return null;
    const rawItems = Array.isArray(raw.items) ? raw.items : [];
    const items = rawItems
      .map((it) => {
        if (!it || typeof it !== "object") return null;
        const name = String(it.name || "").trim();
        if (!name) return null;
        return {
          name,
          estimated_grams: Math.max(0, Number(it.estimated_grams) || 100),
          kcal: Math.max(0, Number(it.kcal) || 0),
          protein_g: Math.max(0, Number(it.protein_g) || 0),
          carbs_g: Math.max(0, Number(it.carbs_g) || 0),
          sugar_g: Math.max(0, Number(it.sugar_g) || 0),
          fat_g: Math.max(0, Number(it.fat_g) || 0),
          saturated_fat_g: Math.max(0, Number(it.saturated_fat_g) || 0),
          fiber_g: Math.max(0, Number(it.fiber_g) || 0),
          salt_g: Math.max(0, Number(it.salt_g) || 0),
          confidence: "medium",
        };
      })
      .filter(Boolean);
    if (!items.length) return null;
    const mealName = String(raw.meal_name || items[0].name || "").trim();
    if (!mealName) return null;
    const mealType = VALID_MEAL_TYPES.has(raw.meal_type) ? raw.meal_type : suggestMealSlotByTime();
    return { meal_name: mealName, meal_type: mealType, items };
  }

  function parseCoachReply(rawText, isStreaming = false) {
    const source = String(rawText || "");
    const meals = [];
    let pendingBlock = false;
    let displayText = source;

    const completeRe = /```[ \t]*meal-log[^\n]*\r?\n([\s\S]*?)```/gi;
    displayText = displayText.replace(completeRe, (_, jsonBody) => {
      try {
        const parsed = JSON.parse(jsonBody.trim());
        const arr = Array.isArray(parsed) ? parsed : [parsed];
        for (const item of arr) {
          const norm = normalizeCoachSuggestedMeal(item);
          if (norm && meals.length < 4) meals.push(norm);
        }
      } catch {
        // ignore malformed JSON block cleanly
      }
      return "";
    });

    const openIdx = displayText.search(/```[ \t]*meal-log\b/i);
    if (openIdx !== -1) {
      displayText = displayText.slice(0, openIdx);
      pendingBlock = true;
    } else if (isStreaming) {
      const partialFence = displayText.search(
        /\n?`{1,3}[ \t]*(?:m(?:e(?:a(?:l(?:-(?:l(?:o(?:g)?)?)?)?)?)?)?)?[ \t]*$/i
      );
      if (partialFence !== -1) {
        displayText = displayText.slice(0, partialFence);
      }
    }

    return { displayText: displayText.trim(), meals, pendingBlock };
  }

  function openCoachMealInDiary(meal) {
    if (!meal || !Array.isArray(meal.items) || !meal.items.length) return;
    switchTab("diary");
    openReviewPanel({
      meal_name: meal.meal_name,
      meal_type: VALID_MEAL_TYPES.has(meal.meal_type) ? meal.meal_type : suggestMealSlotByTime(),
      logged_date: currentDate,
      items: meal.items,
      assumptions: ["Navrženo AI Koučem — před uložením můžeš upravit gramáže nebo chod."],
      clarification_question: null,
      interaction_id: null,
      editingMealId: null,
      customHeading: "Návrh od AI Kouče — zkontroluj a ulož",
    });
  }

  function appendCoachSuggestedMeals(containerEl, meals) {
    if (!containerEl || !Array.isArray(meals) || !meals.length) return;
    const wrap = document.createElement("div");
    wrap.className = "coach-suggested-meals";
    const lbl = document.createElement("div");
    lbl.className = "coach-suggested-label";
    lbl.textContent = "Zapsat návrh do deníku";
    wrap.appendChild(lbl);

    for (const meal of meals) {
      const kcal = Math.round(meal.items.reduce((s, it) => s + (Number(it.kcal) || 0), 0));
      const prot = Math.round(meal.items.reduce((s, it) => s + (Number(it.protein_g) || 0), 0));
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "coach-log-btn";
      btn.innerHTML = `
        <span class="coach-log-btn-left">
          <span class="coach-log-btn-plus">+ Zapsat</span>
          <span class="coach-log-btn-name">${escapeHtml(meal.meal_name)}</span>
        </span>
        <span class="coach-log-btn-meta">${kcal} kcal · ${prot} g B</span>
      `;
      btn.addEventListener("click", () => openCoachMealInDiary(meal));
      wrap.appendChild(btn);
    }
    containerEl.appendChild(wrap);
  }

  function coachStorageKey() {
    return currentUser?.id ? `kalorie_coach_history_${currentUser.id}` : null;
  }

  function saveCoachHistory() {
    const key = coachStorageKey();
    if (!key) return;
    try {
      localStorage.setItem(key, JSON.stringify(coachHistory.slice(-12)));
    } catch {
      // ignore quota/private-mode storage errors
    }
  }

  function restoreCoachHistory() {
    const box = el("coachMessages");
    if (box) box.innerHTML = "";
    coachHistory = [];
    const key = coachStorageKey();
    if (!key) {
      el("coachEmptyState")?.classList.remove("hidden");
      return;
    }
    try {
      const raw = localStorage.getItem(key);
      const parsed = raw ? JSON.parse(raw) : [];
      if (Array.isArray(parsed) && parsed.length > 0) {
        coachHistory = parsed
          .filter((m) => m && (m.role === "user" || m.role === "assistant") && typeof m.text === "string")
          .slice(-12);
        for (const turn of coachHistory) {
          const parsedTurn = turn.role === "assistant" ? parseCoachReply(turn.text, false) : null;
          const visibleText = parsedTurn ? parsedTurn.displayText : turn.text;
          const div = appendCoachMessage(turn.role, visibleText, null, false);
          if (turn.role === "assistant") {
            const meals =
              Array.isArray(turn.suggestedMeals) && turn.suggestedMeals.length
                ? turn.suggestedMeals
                : parsedTurn?.meals || [];
            if (meals.length) appendCoachSuggestedMeals(div, meals);
            if (turn.modelLabel) {
              const meta = document.createElement("div");
              meta.className = "coach-msg-meta";
              meta.textContent = turn.usedFallback ? `⚡ ${turn.modelLabel} (kaskáda)` : `✦ ${turn.modelLabel}`;
              div.appendChild(meta);
            }
          }
        }
        return;
      }
    } catch {
      // ignore corrupted storage
    }
    el("coachEmptyState")?.classList.remove("hidden");
  }

  function appendCoachMessage(role, content, imgDataUrl = null, shouldScroll = true) {
    el("coachEmptyState")?.classList.add("hidden");
    const box = el("coachMessages");
    const div = document.createElement("div");
    div.className = `coach-msg ${role}`;
    if (role === "user") {
      div.innerHTML =
        (imgDataUrl ? `<img class="coach-msg-img" src="${imgDataUrl}" alt="Fotka" />` : "") +
        `<div>${escapeHtml(content).replace(/\n/g, "<br>")}</div>`;
    } else {
      div.innerHTML = renderSimpleMarkdown(content);
    }
    box.appendChild(div);
    if (shouldScroll) div.scrollIntoView({ behavior: "smooth", block: "end" });
    return div;
  }

  function clearCoachImage() {
    coachImageFile = null;
    if (el("coachImageInput")) el("coachImageInput").value = "";
    if (el("coachCameraInput")) el("coachCameraInput").value = "";
    if (el("coachImagePreview")) el("coachImagePreview").src = "";
    el("coachImagePreviewWrap")?.classList.add("hidden");
  }

  function resetCoachChat() {
    coachHistory = [];
    const key = coachStorageKey();
    if (key) {
      try {
        localStorage.removeItem(key);
      } catch {
        // ignore
      }
    }
    clearCoachImage();
    if (el("coachMessages")) el("coachMessages").innerHTML = "";
    el("coachEmptyState")?.classList.remove("hidden");
    showToast("Nová konverzace s koučem");
  }

  async function sendCoachMessage(overrideText = null) {
    if (coachBusy) return;
    if (activeVoiceTarget === "coach") stopVoiceInput();
    const input = el("coachInput");
    const text = (overrideText !== null ? overrideText : input.value).trim();
    if (!text && !coachImageFile) return;

    const imgFile = coachImageFile;
    const imgPreviewUrl = imgFile ? el("coachImagePreview")?.src : null;

    if (overrideText === null) {
      input.value = "";
      resizeCoachTextarea();
    }
    clearCoachImage();

    const userDiv = appendCoachMessage("user", text || "Přiložená fotka", imgPreviewUrl);

    const typingDiv = document.createElement("div");
    typingDiv.className = "coach-msg assistant";
    typingDiv.innerHTML = `<span class="coach-typing">⏳ Připojuji se k AI kouči…</span>`;
    el("coachMessages").appendChild(typingDiv);
    typingDiv.scrollIntoView({ behavior: "smooth", block: "end" });

    coachBusy = true;
    el("coachSendBtn").disabled = true;

    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 65000);
    try {
      const fd = new FormData();
      if (text) fd.append("message", text);
      fd.append("target_date", currentDate);
      if (coachHistory.length > 0) {
        fd.append(
          "history_json",
          JSON.stringify(coachHistory.slice(-8).map((m) => ({ role: m.role, text: m.text })))
        );
      }
      if (imgFile) {
        const compressed = await compressImageFile(imgFile, 1024, 0.8);
        fd.append("image", compressed);
      }

      const res = await fetch("/api/coach/stream", { method: "POST", body: fd, signal: controller.signal });
      if (res.status === 401) {
        showAuthOverlay();
        throw new Error("Vyžadováno přihlášení.");
      }
      if (!res.ok) {
        const errData = await res.json().catch(() => ({}));
        throw new Error(errData.detail || `Chyba serveru (${res.status})`);
      }

      const reader = res.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let buffer = "";
      let fullReply = "";
      let usedModelLabel = "";
      let usedFallback = false;

      const handleSseBlock = (block) => {
        const dataLines = [];
        for (const rawLine of block.split(/\r?\n/)) {
          const line = rawLine.trim();
          if (!line || line.startsWith(":")) continue;
          if (line.startsWith("data:")) {
            dataLines.push(line.slice(5).trim());
          }
        }
        if (!dataLines.length) return;
        let evt;
        try {
          evt = JSON.parse(dataLines.join("\n"));
        } catch {
          return;
        }
        if (evt.type === "status" && evt.text && !fullReply) {
          typingDiv.innerHTML = `<span class="coach-typing">${escapeHtml(evt.text)}</span>`;
        } else if (evt.type === "delta" && evt.text) {
          fullReply += evt.text;
          const live = parseCoachReply(fullReply, true);
          typingDiv.innerHTML =
            renderSimpleMarkdown(live.displayText || "") +
            (live.pendingBlock ? `<div class="coach-msg-meta">⏳ Připravuji návrhy k zapsání…</div>` : "");
          typingDiv.scrollIntoView({ behavior: "auto", block: "end" });
        } else if (evt.type === "done") {
          if (evt.model_fallback) usedFallback = true;
          usedModelLabel = evt.model_label || MODEL_NAMES[evt.model] || evt.model || "";
        } else if (evt.type === "error") {
          throw new Error(evt.detail || "Chyba streamování odpovědi.");
        }
      };

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const parts = buffer.split(/\r?\n\r?\n/);
        buffer = parts.pop() || "";
        for (const block of parts) {
          handleSseBlock(block);
        }
      }
      buffer += decoder.decode();
      if (buffer.trim()) {
        handleSseBlock(buffer);
      }

      const finalParsed = parseCoachReply(fullReply, false);
      if (!finalParsed.displayText && !finalParsed.meals.length) {
        throw new Error("AI Kouč vrátil prázdnou odpověď.");
      }
      typingDiv.innerHTML = renderSimpleMarkdown(finalParsed.displayText || "Tady jsou návrhy k zapsání:");
      if (finalParsed.meals.length) {
        appendCoachSuggestedMeals(typingDiv, finalParsed.meals);
      }
      if (usedModelLabel) {
        const meta = document.createElement("div");
        meta.className = "coach-msg-meta";
        meta.textContent = usedFallback ? `⚡ ${usedModelLabel} (kaskáda)` : `✦ ${usedModelLabel}`;
        typingDiv.appendChild(meta);
      }
      typingDiv.scrollIntoView({ behavior: "smooth", block: "end" });
      coachHistory.push({ role: "user", text: text || "Přiložená fotka" });
      coachHistory.push({
        role: "assistant",
        text: finalParsed.displayText || "Tady jsou návrhy k zapsání:",
        suggestedMeals: finalParsed.meals,
        modelLabel: usedModelLabel || "",
        usedFallback,
      });
      saveCoachHistory();
    } catch (err) {
      const msg = err.name === "AbortError" ? "Vypršel časový limit odpovědi (65 s). Zkus to znovu." : err.message;
      typingDiv.innerHTML = `<div style="color: var(--danger);">${escapeHtml(msg)}</div>`;
      if (text && !imgFile) {
        const retryBtn = document.createElement("button");
        retryBtn.type = "button";
        retryBtn.className = "btn btn-secondary btn-sm";
        retryBtn.style.marginTop = "8px";
        retryBtn.textContent = "↻ Zkusit znovu";
        retryBtn.addEventListener("click", () => {
          if (coachBusy) return;
          userDiv.remove();
          typingDiv.remove();
          sendCoachMessage(text);
        });
        typingDiv.appendChild(retryBtn);
      }
    } finally {
      clearTimeout(timer);
      coachBusy = false;
      el("coachSendBtn").disabled = false;
    }
  }

  // --- Wire Events ---

  el("jumpTodayBtn")?.addEventListener("click", () => setDate(formatLocalDate(new Date())));
  el("favJumpTodayBtn")?.addEventListener("click", () => setDate(formatLocalDate(new Date())));
  el("copyYesterdayBtn")?.addEventListener("click", handleCopyYesterday);
  el("rescanBarcodeLabelBtn")?.addEventListener("click", () => {
    if (!draftMeal?.barcode) return;
    openBarcodeLabelRescan(draftMeal.barcode, el("reviewMealName")?.value.trim() || draftMeal.meal_name);
  });
  window.addEventListener("online", updateOnlineStatus);
  window.addEventListener("offline", updateOnlineStatus);
  el("prevDayBtn").addEventListener("click", () => setDate(shiftDate(currentDate, -1)));
  el("nextDayBtn").addEventListener("click", () => setDate(shiftDate(currentDate, 1)));
  el("manualMealBtn")?.addEventListener("click", openManualMealReview);
  el("datePicker").addEventListener("change", (e) => {
    if (e.target.value) setDate(e.target.value);
  });

  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  el("analyzeForm").addEventListener("submit", handleAnalyzeSubmit);
  el("mealTextInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      if (activeVoiceTarget === "diary") stopVoiceInput();
      if (!el("analyzeBtn").disabled) {
        el("analyzeForm").requestSubmit();
      }
    }
  });
  el("mealImageInput").addEventListener("change", handleImageSelect);
  el("mealCameraInput")?.addEventListener("change", handleImageSelect);
  el("photoPickerBtn")?.addEventListener("click", (e) => {
    e.stopPropagation();
    const menu = el("photoPickerMenu");
    if (!menu) return;
    const isOpening = menu.classList.contains("hidden");
    menu.classList.toggle("hidden", !isOpening);
    el("photoPickerBtn")?.setAttribute("aria-expanded", String(isOpening));
  });
  el("pickCameraBtn")?.addEventListener("click", () => {
    closePhotoMenu();
    el("mealCameraInput")?.click();
  });
  el("pickGalleryBtn")?.addEventListener("click", () => {
    closePhotoMenu();
    el("mealImageInput")?.click();
  });
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".photo-picker-wrap")) closePhotoMenu();
  });
  el("removeImageBtn").addEventListener("click", clearSelectedImage);
  el("openBarcodeBtn")?.addEventListener("click", openBarcodeModal);
  el("closeBarcodeBtn")?.addEventListener("click", closeBarcodeModal);
  el("fallbackLabelInput")?.addEventListener("change", handleFallbackLabelUpload);
  el("fallbackLabelGalleryInput")?.addEventListener("change", handleFallbackLabelUpload);
  el("voiceInputBtn")?.addEventListener("click", () => toggleVoiceInput("diary"));
  el("coachVoiceBtn")?.addEventListener("click", () => toggleVoiceInput("coach"));
  document.querySelectorAll("[data-day-mode]").forEach((btn) => {
    btn.addEventListener("click", () => setDayMode(btn.dataset.dayMode));
  });
  document.querySelectorAll("[data-goal-preset]").forEach((btn) => {
    btn.addEventListener("click", () => setActiveGoalPreset(btn.dataset.goalPreset));
  });
  el("manualBarcodeForm")?.addEventListener("submit", (e) => {
    e.preventDefault();
    lookupBarcodeAndOpen(el("manualBarcodeInput").value);
  });
  document.addEventListener("paste", handlePaste);

  document.querySelectorAll("#modeToggle .mode-btn").forEach((btn) => {
    btn.addEventListener("click", () => applySelectedMode(btn.dataset.mode));
  });
  document.querySelectorAll("[data-scale-meal]").forEach((btn) => {
    btn.addEventListener("click", () => scaleDraftMeal(parseFloat(btn.dataset.scaleMeal)));
  });

  const logCard = document.querySelector(".log-card");
  if (logCard) {
    logCard.addEventListener("dragover", (e) => {
      e.preventDefault();
      logCard.classList.add("drag-over");
    });
    logCard.addEventListener("dragleave", () => {
      logCard.classList.remove("drag-over");
    });
    logCard.addEventListener("drop", (e) => {
      e.preventDefault();
      logCard.classList.remove("drag-over");
      const file = e.dataTransfer?.files?.[0];
      if (file) setSelectedImageFile(file, "Obrázek přetažen 📷");
    });
  }

  el("closeReviewBtn").addEventListener("click", closeReviewPanel);
  el("reviewItemsList").addEventListener("input", handleReviewItemInput);
  el("reviewItemsList").addEventListener("click", (e) => {
    const rm = e.target.closest("[data-remove-idx]");
    if (!rm || !draftMeal) return;
    draftMeal.items.splice(Number(rm.dataset.removeIdx), 1);
    renderReviewItems();
  });
  el("addItemBtn").addEventListener("click", () => {
    if (!draftMeal) return;
    const newItem = {
      name: "Nová položka",
      estimated_grams: 100,
      kcal: 100,
      protein_g: 5,
      carbs_g: 10,
      sugar_g: 2,
      fat_g: 3,
      saturated_fat_g: 1,
      fiber_g: 1,
      salt_g: 0.2,
      confidence: "high",
    };
    newItem._perGram = buildPerGramRates(newItem);
    draftMeal.items.push(newItem);
    renderReviewItems();
  });

  el("refineBtn").addEventListener("click", handleRefine);
  el("refineInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      handleRefine();
    }
  });
  el("saveMealBtn").addEventListener("click", handleSaveMeal);

  el("mealsContainer").addEventListener("click", handleMealsClick);
  el("favoritesList").addEventListener("click", handleRelogClick);
  el("recentList").addEventListener("click", handleRelogClick);

  el("newCoachChatBtn")?.addEventListener("click", resetCoachChat);
  el("coachForm")?.addEventListener("submit", (e) => {
    e.preventDefault();
    sendCoachMessage();
  });
  el("coachInput")?.addEventListener("input", resizeCoachTextarea);
  el("coachInput")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      sendCoachMessage();
    }
  });
  el("coachPhotoPickerBtn")?.addEventListener("click", (e) => {
    e.stopPropagation();
    const menu = el("coachPhotoPickerMenu");
    if (!menu) return;
    const isOpening = menu.classList.contains("hidden");
    closePhotoMenu();
    if (isOpening) {
      menu.classList.remove("hidden");
      el("coachPhotoPickerBtn")?.setAttribute("aria-expanded", "true");
    }
  });
  el("coachPickCameraBtn")?.addEventListener("click", () => {
    closePhotoMenu();
    el("coachCameraInput")?.click();
  });
  el("coachPickGalleryBtn")?.addEventListener("click", () => {
    closePhotoMenu();
    el("coachImageInput")?.click();
  });
  el("coachImageInput")?.addEventListener("change", (e) => {
    const file = e.target.files?.[0];
    if (file) setCoachImageFile(file);
  });
  el("coachCameraInput")?.addEventListener("change", (e) => {
    const file = e.target.files?.[0];
    if (file) setCoachImageFile(file);
  });
  el("removeCoachImageBtn")?.addEventListener("click", clearCoachImage);
  document.querySelectorAll("[data-coach-prompt]").forEach((btn) => {
    btn.addEventListener("click", () => sendCoachMessage(btn.dataset.coachPrompt));
  });

  el("goalsForm").addEventListener("submit", handleSaveGoals);
  el("calcTdeeBtn").addEventListener("click", calculateTdee);
  el("importJsonInput")?.addEventListener("change", handleImportJson);
  el("authForm")?.addEventListener("submit", handleAuthSubmit);
  el("resetPasswordForm")?.addEventListener("submit", handleResetPasswordSubmit);
  el("forgotPasswordLink")?.addEventListener("click", () => setAuthMode("reset"));
  el("backToLoginLink")?.addEventListener("click", () => setAuthMode("login"));
  el("changePasswordForm")?.addEventListener("submit", handleChangePasswordSubmit);
  el("regenRecoveryForm")?.addEventListener("submit", handleRegenerateRecoveryKey);
  el("closeRecoveryModalBtn")?.addEventListener("click", closeRecoveryKeyModal);
  el("copyRecoveryKeyBtn")?.addEventListener("click", async () => {
    const code = el("recoveryKeyValue")?.textContent?.trim();
    if (!code) return;
    try {
      await navigator.clipboard.writeText(code);
      showToast("Obnovovací kód zkopírován ✓");
    } catch {
      showToast("Označ kód a zkopíruj ho ručně (Ctrl+C)");
    }
  });
  el("apiKeyForm")?.addEventListener("submit", handleSaveApiKey);
  el("accurateModelSelect")?.addEventListener("change", handleAccurateModelChange);
  el("habitsConfigForm")?.addEventListener("submit", handleSaveHabitsConfig);
  el("logoutBtn")?.addEventListener("click", handleLogout);
  document.querySelectorAll("[data-theme-choice]").forEach((btn) => {
    btn.addEventListener("click", () => applyTheme(btn.dataset.themeChoice));
  });
  applyTheme(themeChoice);
  el("weightForm")?.addEventListener("submit", handleWeightSubmit);
  const handleStatsJumpClick = (e) => {
    const row = e.target.closest("[data-jump-date]");
    if (!row) return;
    const targetDate = row.dataset.jumpDate;
    if (!targetDate) return;
    setDate(targetDate);
    switchTab("diary");
  };
  el("weekChart")?.addEventListener("click", handleStatsJumpClick);
  el("weekTable")?.addEventListener("click", handleStatsJumpClick);
  el("weightRecentList")?.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-del-weight]");
    if (!btn) return;
    const d = btn.dataset.delWeight;
    if (!confirm(`Opravdu smazat záznam váhy pro ${d}?`)) return;
    try {
      await api(`/api/weight/${d}`, { method: "DELETE" });
      showToast("Záznam váhy smazán");
      await loadWeightHistory();
    } catch (err) {
      showToast(err.message);
    }
  });
  document.querySelectorAll("[data-water-delta]").forEach((btn) => {
    btn.addEventListener("click", () => updateWaterDelta(Number(btn.dataset.waterDelta)));
  });
  el("supplementsChips")?.addEventListener("click", (e) => {
    const chip = e.target.closest("[data-toggle-supp]");
    if (!chip) return;
    toggleSupplement(chip.dataset.toggleSupp);
  });
  el("installAppBtn")?.addEventListener("click", handleInstallClick);
  updateInstallUI();
  el("goToApiKeyBtn")?.addEventListener("click", () => {
    switchTab("goals");
    const aiGroup = document.querySelector('[data-settings-group="ai"]');
    if (aiGroup) aiGroup.open = true;
    el("accountApiKeyInput")?.focus();
  });
  el("topbarSearchInput")?.addEventListener("input", (e) => {
    const val = e.target.value;
    el("topbarSearchClear")?.classList.toggle("hidden", !val.trim());
    checkSearchEasterEgg(val);
    if (activeTab === "goals") filterSettings(val);
    else if (activeTab === "favorites") filterFavoritesAndRecent(val);
  });
  el("topbarSearchClear")?.addEventListener("click", () => {
    const inp = el("topbarSearchInput");
    if (!inp) return;
    inp.value = "";
    el("topbarSearchClear")?.classList.add("hidden");
    if (activeTab === "goals") filterSettings("");
    else if (activeTab === "favorites") filterFavoritesAndRecent("");
    inp.focus();
  });
  document.querySelectorAll(".auth-tab").forEach((tab) => {
    tab.addEventListener("click", () => setAuthMode(tab.dataset.authMode));
  });
  document.querySelectorAll("[data-toggle-password]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const targetId = btn.dataset.togglePassword;
      const input = targetId ? el(targetId) : null;
      if (!input) return;
      setPasswordFieldVisibility(btn, input.type === "password");
    });
  });

  function applyDetailToggle() {
    document.body.classList.toggle("hide-details", !showDetailNutrients);
    const btn = el("detailNutrientsToggle");
    if (btn) {
      btn.textContent = showDetailNutrients
        ? "Skrýt detailní živiny ▴"
        : "Zobrazit cukry, nas. tuky, vlákninu a sůl ▾";
    }
  }

  el("detailNutrientsToggle")?.addEventListener("click", () => {
    showDetailNutrients = !showDetailNutrients;
    localStorage.setItem("kalorie_show_details", String(showDetailNutrients));
    applyDetailToggle();
  });
  applyDetailToggle();

  // --- Fun Easter Eggs (zero UI clutter, zero API calls) ---

  function launchConfetti(emojis = ["🍗", "🥦", "💪", "🥑", "🔥", "⭐"], count = 24) {
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    const layer = document.createElement("div");
    layer.className = "easter-confetti-layer";
    for (let i = 0; i < count; i++) {
      const piece = document.createElement("span");
      piece.className = "easter-confetti-piece";
      piece.textContent = emojis[i % emojis.length];
      piece.style.left = `${Math.random() * 96 + 2}%`;
      piece.style.animationDelay = `${(Math.random() * 0.45).toFixed(2)}s`;
      piece.style.setProperty("--fall-dur", `${(1.4 + Math.random() * 1.1).toFixed(2)}s`);
      piece.style.setProperty("--drift-x", `${Math.round((Math.random() - 0.5) * 160)}px`);
      piece.style.setProperty("--spin-deg", `${Math.round((Math.random() > 0.5 ? 1 : -1) * (360 + Math.random() * 360))}deg`);
      layer.appendChild(piece);
    }
    document.body.appendChild(layer);
    setTimeout(() => layer.remove(), 3100);
  }

  function triggerGoldRingPulse(durationMs = 3600) {
    const wrap = document.querySelector(".kcal-ring-wrap");
    if (!wrap) return;
    wrap.classList.add("ring-gold-pulse");
    clearTimeout(triggerGoldRingPulse._t);
    triggerGoldRingPulse._t = setTimeout(() => wrap.classList.remove("ring-gold-pulse"), durationMs);
  }

  function triggerBarrelRoll() {
    const shell = document.querySelector(".app-shell");
    if (!shell) return;
    shell.classList.remove("barrel-roll");
    void shell.offsetWidth;
    shell.classList.add("barrel-roll");
    setTimeout(() => shell.classList.remove("barrel-roll"), 1150);
  }

  function eggOncePerKey(storageKey) {
    try {
      if (localStorage.getItem(storageKey)) return false;
      localStorage.setItem(storageKey, "1");
      return true;
    } catch {
      return false;
    }
  }

  function getMealEasterEggMessage(mealName, items, totalKcal) {
    const now = new Date();
    const hour = now.getHours();
    const minute = now.getMinutes();
    if (hour < 4 || (hour === 4 && minute <= 30)) {
      if (eggOncePerKey(`kalorie_egg_owl_${currentDate}`)) {
        return "🦉 Půlnoční nájezd na lednici zaznamenán. Nikomu to neřeknu!";
      }
    }

    const haystack = normalizeSearchText(
      `${mealName} ${(items || []).map((i) => i.name).join(" ")}`
    );
    if (totalKcal <= 0 && /\b(nic|vzduch|voda|nicota)\b/.test(haystack)) {
      return "💨 0 kcal — fotosyntéza úspěšně aktivována.";
    }
    if (/\b(pivo|plzen|pilsner|radegast|kozel|branik|desitka|dvanactka|pivecko)\b/.test(haystack)) {
      return "🍺 Tekutý chleba zapsán. Český izotonický nápoj schválen.";
    }
    if (/\b(kebab|doner|durum|gyros)\b/.test(haystack)) {
      return "🌯 Kebab zapsán! Salát uvnitř se počítá jako zelenina, ne?";
    }
    if (/\b(svickova|gulas|rizek|smazak|smazeny syr|vepro knedlo)\b/.test(haystack)) {
      return "🇨🇿 Česká klasika zapsána. Babička by byla pyšná!";
    }
    if (/\b(pizza|burger|cheeseburger|big mac|mekac|mcdonald|kfc)\b/.test(haystack)) {
      return "🍕 Soul food zapsán. Zítra dáme o sérii dřepů navíc!";
    }
    if (/\b(kure.*ryz|tvaroh|protein|whey|skyr)\b/.test(haystack)) {
      return "💪 Klasický gym-bro fuel! Anabolismus +10.";
    }
    if (/\b(kava|espresso|cappuccino|latte|monster|red bull|redbull|energitak)\b/.test(haystack)) {
      return "☕ Kofein zapsán. Krevní oběh oficiálně nastartován.";
    }
    return null;
  }

  function checkSniperEasterEgg(dayData) {
    const goalKcal = Number(dayData?.goals?.daily_kcal || 0);
    const eatenKcal = Number(dayData?.totals?.kcal || 0);
    if (goalKcal < 800 || eatenKcal < 500) return;
    if (Math.abs(goalKcal - eatenKcal) > 25) return;
    if (!eggOncePerKey(`kalorie_egg_sniper_${dayData.date}`)) return;

    const goalProt = Number(dayData?.goals?.protein_g || 0);
    const eatenProt = Number(dayData?.totals?.protein_g || 0);
    const protHit = goalProt > 0 && eatenProt >= goalProt * 0.95;

    triggerGoldRingPulse(4200);
    launchConfetti(["🎯", "🏆", "🔥", "💪", "✨"], 26);
    setTimeout(() => {
      showToast(
        protHit
          ? "🎯 ABSOLUTNÍ SNIPER! Kalorie na chlup a bílkoviny splněny!"
          : "🎯 Kalorický sniper! Trefeno na pár kalorií přesně!",
        4600
      );
    }, 350);
  }

  function checkWaterEasterEgg(prevMl, habits) {
    const curMl = Number(habits?.water_ml || 0);
    const goalMl = Number(habits?.water_goal_ml || 2500);
    if (curMl >= 5000 && prevMl < 5000 && eggOncePerKey(`kalorie_egg_whale_${currentDate}`)) {
      launchConfetti(["🐋", "🌊", "💧", "🫧"], 22);
      showToast("🐋 5 litrů vody?! Nejsi náhodou velryba?", 4200);
      return;
    }
    if (goalMl > 0 && curMl >= goalMl && prevMl < goalMl && eggOncePerKey(`kalorie_egg_water_${currentDate}`)) {
      launchConfetti(["💧", "🌊", "🧊", "✨"], 20);
      showToast("💧 Pitný režim splněn! Ledviny ti posílají srdíčko.", 4000);
    }
  }

  const BRAND_EGG_QUOTES = [
    "💪 Anabolické okno právě otevřeno na 42 minut!",
    "🔥 Tvá bazální rychlost stoupla o 0,001 kcal z toho klikání.",
    "🍗 Tajný režim: Kalorie o víkendu se nepočítají (kecám, počítají).",
    "🥦 +500 k odhodlání. Ale tu vodu si stejně dopij!",
    "⚡ Bílkoviny najety. Svaly schvalují toto klikání.",
  ];
  let brandClickCount = 0;
  let brandClickTimer = null;
  document.querySelector(".topbar .brand")?.addEventListener("click", () => {
    brandClickCount += 1;
    clearTimeout(brandClickTimer);
    brandClickTimer = setTimeout(() => {
      brandClickCount = 0;
    }, 1400);

    const brandEl = document.querySelector(".topbar .brand");
    if (brandClickCount === 5) {
      brandEl?.classList.remove("brand-spin");
      void brandEl?.offsetWidth;
      brandEl?.classList.add("brand-spin");
      launchConfetti(["🍗", "🥦", "💪", "🥑", "🔥", "⭐"], 26);
      const quote = BRAND_EGG_QUOTES[Math.floor(Math.random() * BRAND_EGG_QUOTES.length)];
      showToast(quote, 4200);
    } else if (brandClickCount === 10) {
      brandClickCount = 0;
      brandEl?.classList.remove("brand-spin");
      void brandEl?.offsetWidth;
      brandEl?.classList.add("brand-spin");
      triggerGoldRingPulse(4500);
      launchConfetti(["🏆", "💪", "⚡", "👑", "🔥"], 36);
      showToast("🏆 LIGHT WEIGHT BABY! (Tajný level 2 odemčen)", 4500);
    }
  });

  const RING_EGG_QUOTES = [
    "🍽️ Nejlepší cvik na břicho? Odtlačení se od stolu.",
    "🏃 Kdyby se chození k lednici počítalo jako kardio, už máš maraton.",
    "🥚 Bílkoviny jsou kámoš, tuky taky — jen kalorie hlídají skóre.",
    "🎯 Konzistence vždycky porazí dokonalost. Jedeš dobře!",
    "🥗 Jeden salát z tebe neudělá atleta a jeden burger ti nezničí formu.",
  ];
  let ringClickCount = 0;
  let ringClickTimer = null;
  document.querySelector(".kcal-ring-wrap")?.addEventListener("click", () => {
    ringClickCount += 1;
    clearTimeout(ringClickTimer);
    ringClickTimer = setTimeout(() => {
      ringClickCount = 0;
    }, 1400);
    if (ringClickCount >= 5) {
      ringClickCount = 0;
      const wrap = document.querySelector(".kcal-ring-wrap");
      wrap?.classList.remove("ring-spin");
      void wrap?.offsetWidth;
      wrap?.classList.add("ring-spin");
      const quote = RING_EGG_QUOTES[Math.floor(Math.random() * RING_EGG_QUOTES.length)];
      showToast(quote, 4400);
    }
  });

  let lastSearchEgg = "";
  function checkSearchEasterEgg(rawVal) {
    const q = normalizeSearchText(rawVal);
    if (!q || q === lastSearchEgg) return;
    if (q === "cheatday" || q === "cheat day") {
      lastSearchEgg = q;
      launchConfetti(["🍕", "🍩", "🍔", "🍟", "🍦"], 30);
      showToast("🎉 Cheat day aktivován! (Kalorie ale počítám dál, sorry.)", 4400);
    } else if (q === "arnold") {
      lastSearchEgg = q;
      launchConfetti(["💪", "🏆", "🏋️", "🔥"], 28);
      showToast("🏆 „I'll be back... pro další porci tvarohu.“ — Arnold", 4400);
    } else if (q === "42") {
      lastSearchEgg = q;
      showToast("🌌 42 — odpověď na život, vesmír a gramy bílkovin na porci.", 4400);
    } else if (q === "barrel" || q === "do a barrel roll") {
      lastSearchEgg = q;
      triggerBarrelRoll();
      showToast("🌀 Do a barrel roll!", 3200);
    } else if (q.length < 2) {
      lastSearchEgg = "";
    }
  }

  const KONAMI_SEQ = [
    "ArrowUp",
    "ArrowUp",
    "ArrowDown",
    "ArrowDown",
    "ArrowLeft",
    "ArrowRight",
    "ArrowLeft",
    "ArrowRight",
    "b",
    "a",
  ];
  let konamiPos = 0;
  document.addEventListener("keydown", (e) => {
    const expected = KONAMI_SEQ[konamiPos];
    const key = e.key.length === 1 ? e.key.toLowerCase() : e.key;
    if (key === expected) {
      konamiPos += 1;
      if (konamiPos === KONAMI_SEQ.length) {
        konamiPos = 0;
        const wrap = document.querySelector(".kcal-ring-wrap");
        wrap?.classList.add("ring-rainbow");
        setTimeout(() => wrap?.classList.remove("ring-rainbow"), 7000);
        launchConfetti(["🕹️", "🌈", "💪", "🍗", "🔥", "⭐"], 40);
        showToast("🕹️ KONAMI CODE! +9999 imaginárních bílkovin (do deníku se fakt nepíšou).", 5000);
      }
    } else {
      konamiPos = key === KONAMI_SEQ[0] ? 1 : 0;
    }
  });

  // Register PWA Service Worker
  if ("serviceWorker" in navigator) {
    window.addEventListener("load", () => {
      navigator.serviceWorker.register("/sw.js").catch(() => {});
    });
  }

  // Initial auth check + load
  bootstrapAuth();
})();
