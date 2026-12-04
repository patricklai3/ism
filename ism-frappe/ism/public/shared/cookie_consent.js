/**
 * ISM Shared Customer Cookie Consent Widget & Public API
 * Classic IIFE script (zero build step) exposing window.ISMCookieConsent.
 * Safe DOM construction only; zero browser storage dependencies.
 */
(function (global, doc) {
	"use strict";

	var DEFAULT_COOKIE_NAME = "ism_cookie_consent";
	var DEFAULT_POLICY_VERSION = "1.0";
	var DEFAULT_TTL_DAYS = 180;
	var SAVE_ENDPOINT = "/api/method/ism.api.consent.save_cookie_consent";
	var CID_PATTERN = /^cc_[A-Za-z0-9_-]{16,48}$/;
	var DEFAULT_BANNER_TEXT =
		"We use essential cookies to keep your service portal secure and working properly. You can choose whether to allow optional functional or analytics cookies.";
	var DEFAULT_POLICY_SUMMARY =
		"Essential cookies are always active because they are required for security, session sign-in, and checkout. Optional categories remain off unless you turn them on.";

	var listeners = [];
	var bannerEl = null;
	var modalBackdropEl = null;
	var modalEl = null;
	var functionalSwitchEl = null;
	var analyticsSwitchEl = null;
	var lastFocusedEl = null;

	function cleanStr(val) {
		if (val === null || val === undefined) {
			return "";
		}
		return String(val).trim();
	}

	function sanitizePolicyUrl(rawUrl) {
		var url = cleanStr(rawUrl);
		if (!url || url.length > 500) {
			return "";
		}
		if (url.indexOf("//") === 0) {
			return "";
		}
		if (
			url.indexOf("https://") === 0 ||
			url.indexOf("http://") === 0 ||
			url.indexOf("/") === 0
		) {
			return url;
		}
		return "";
	}

	function readBootConfig() {
		var el = doc.getElementById("ism-cookie-consent-boot");
		if (!el || !el.textContent) {
			return null;
		}
		try {
			var parsed = JSON.parse(el.textContent);
			return parsed && typeof parsed === "object" ? parsed : null;
		} catch (_err) {
			return null;
		}
	}

	function readCsrfToken() {
		var selectors = [
			'meta[name="ism-csrf-token"]',
			'meta[name="csrf-token"]',
		];
		for (var i = 0; i < selectors.length; i += 1) {
			var meta = doc.querySelector(selectors[i]);
			if (meta) {
				var content = cleanStr(meta.getAttribute("content"));
				if (content) {
					return content;
				}
			}
		}
		if (global.frappe && typeof global.frappe.csrf_token === "string") {
			var frappeToken = cleanStr(global.frappe.csrf_token);
			if (frappeToken && frappeToken !== "None") {
				return frappeToken;
			}
		}
		return "";
	}

	function generateConsentId() {
		var alphabet =
			"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
		var out = "cc_";
		if (global.crypto && typeof global.crypto.getRandomValues === "function") {
			var bytes = new Uint8Array(24);
			global.crypto.getRandomValues(bytes);
			for (var i = 0; i < bytes.length; i += 1) {
				out += alphabet.charAt(bytes[i] % alphabet.length);
			}
			return out;
		}
		for (var j = 0; j < 24; j += 1) {
			out += alphabet.charAt(Math.floor(Math.random() * alphabet.length));
		}
		return out;
	}

	function readRawCookie(name) {
		var allCookies = doc.cookie ? doc.cookie.split(";") : [];
		var prefix = name + "=";
		for (var i = 0; i < allCookies.length; i += 1) {
			var part = allCookies[i].trim();
			if (part.indexOf(prefix) === 0) {
				return part.slice(prefix.length);
			}
		}
		return "";
	}

	function parseConsentRecord(rawObj, expectedVersion, ttlDays) {
		if (!rawObj || typeof rawObj !== "object") {
			return null;
		}
		var rawVersion =
			rawObj.v !== undefined ? rawObj.v : rawObj.policy_version;
		var rawCid = rawObj.cid !== undefined ? rawObj.cid : rawObj.consent_id;
		var rawTs = rawObj.ts !== undefined ? rawObj.ts : rawObj.timestamp;
		var rawEssential =
			rawObj.e !== undefined ? rawObj.e : rawObj.essential;
		var rawFunctional =
			rawObj.f !== undefined ? rawObj.f : rawObj.functional;
		var rawAnalytics =
			rawObj.a !== undefined ? rawObj.a : rawObj.analytics;

		var version = cleanStr(rawVersion);
		var cid = cleanStr(rawCid);
		var ts = Number(rawTs);
		var essential = Boolean(rawEssential === 1 || rawEssential === true);
		if (!version || version !== expectedVersion) {
			return null;
		}
		if (!CID_PATTERN.test(cid) || !essential) {
			return null;
		}
		if (!isFinite(ts) || ts <= 0) {
			return null;
		}
		var nowSec = Math.floor(Date.now() / 1000);
		var maxAgeSec = ttlDays * 86400;
		if (nowSec - ts > maxAgeSec) {
			return null;
		}
		return {
			v: version,
			cid: cid,
			e: 1,
			f: rawFunctional === 1 || rawFunctional === true ? 1 : 0,
			a: rawAnalytics === 1 || rawAnalytics === true ? 1 : 0,
			ts: Math.floor(ts),
		};
	}

	function parseCookieConsent(cookieName, expectedVersion, ttlDays) {
		var raw = readRawCookie(cookieName);
		if (!raw || raw.length > 512) {
			return null;
		}
		try {
			var decoded = decodeURIComponent(raw);
			var parsed = JSON.parse(decoded);
			return parseConsentRecord(parsed, expectedVersion, ttlDays);
		} catch (_err) {
			return null;
		}
	}

	function writeConsentCookie(cookieName, record, ttlDays) {
		var serialized = encodeURIComponent(JSON.stringify(record));
		var maxAge = Math.max(86400, ttlDays * 86400);
		var parts = [
			cookieName + "=" + serialized,
			"Path=/",
			"Max-Age=" + maxAge,
			"SameSite=Lax",
		];
		if (global.location && global.location.protocol === "https:") {
			parts.push("Secure");
		}
		doc.cookie = parts.join("; ");
	}

	var boot = readBootConfig() || {};
	var enabled = Boolean(boot.enabled);
	var cookieName = cleanStr(boot.cookie_name) || DEFAULT_COOKIE_NAME;
	var policyVersion = cleanStr(boot.policy_version) || DEFAULT_POLICY_VERSION;
	var ttlDays = Number(boot.ttl_days);
	if (!isFinite(ttlDays) || ttlDays < 1 || ttlDays > 365) {
		ttlDays = DEFAULT_TTL_DAYS;
	}
	var surface = cleanStr(boot.surface) || "other";
	var bannerText = cleanStr(boot.banner_text) || DEFAULT_BANNER_TEXT;
	var policySummary = cleanStr(boot.policy_summary) || DEFAULT_POLICY_SUMMARY;
	var privacyPolicyUrl = sanitizePolicyUrl(boot.privacy_policy_url);
	var cookieInventory = Array.isArray(boot.cookie_inventory)
		? boot.cookie_inventory
		: [];
	var gpcDetected = Boolean(
		boot.gpc_detected ||
			(global.navigator && global.navigator.globalPrivacyControl === true)
	);

	var cookieRecord = parseCookieConsent(cookieName, policyVersion, ttlDays);
	var bootRecord = parseConsentRecord(
		boot.current_consent,
		policyVersion,
		ttlDays
	);
	var initialRecord = cookieRecord || bootRecord;

	var state = {
		decided: Boolean(initialRecord),
		essential: true,
		functional: Boolean(initialRecord && initialRecord.f === 1),
		analytics: Boolean(initialRecord && initialRecord.a === 1),
		policyVersion: policyVersion,
		consentId: initialRecord ? initialRecord.cid : "",
		timestamp: initialRecord ? initialRecord.ts : null,
		gpcDetected: gpcDetected,
		surface: surface,
	};

	function getStateSnapshot() {
		return {
			decided: Boolean(state.decided),
			essential: true,
			functional: Boolean(state.decided && state.functional),
			analytics: Boolean(state.decided && state.analytics),
			policyVersion: state.policyVersion,
			consentId: state.consentId,
			timestamp: state.timestamp,
			gpcDetected: state.gpcDetected,
			surface: state.surface,
		};
	}

	function hasConsent(category) {
		var key = cleanStr(category).toLowerCase();
		if (key === "essential") {
			return true;
		}
		if (!state.decided) {
			return false;
		}
		if (key === "functional") {
			return Boolean(state.functional);
		}
		if (key === "analytics") {
			return Boolean(state.analytics);
		}
		return false;
	}

	function notifyChange() {
		var snapshot = getStateSnapshot();
		for (var i = 0; i < listeners.length; i += 1) {
			try {
				listeners[i](snapshot);
			} catch (_err) {
				// Isolate subscriber errors so consent persistence never breaks.
			}
		}
		try {
			var evt = new CustomEvent("ism:cookie-consent-changed", {
				detail: snapshot,
			});
			global.dispatchEvent(evt);
			doc.dispatchEvent(evt);
		} catch (_err) {
			// Ignore environments without CustomEvent constructor.
		}
	}

	function onChange(fn) {
		if (typeof fn !== "function") {
			return function () {};
		}
		listeners.push(fn);
		return function unsubscribe() {
			var idx = listeners.indexOf(fn);
			if (idx !== -1) {
				listeners.splice(idx, 1);
			}
		};
	}

	function runWhenConsented(category, fn) {
		if (typeof fn !== "function") {
			return function () {};
		}
		if (hasConsent(category)) {
			try {
				fn(getStateSnapshot());
			} catch (_err) {
				// Isolate callback errors.
			}
			return function () {};
		}
		var unsub = null;
		unsub = onChange(function (nextState) {
			if (hasConsent(category)) {
				if (unsub) {
					unsub();
					unsub = null;
				}
				try {
					fn(nextState);
				} catch (_err) {
					// Isolate callback errors.
				}
			}
		});
		return function cancel() {
			if (unsub) {
				unsub();
				unsub = null;
			}
		};
	}

	function createEl(tag, className, text) {
		var el = doc.createElement(tag);
		if (className) {
			el.className = className;
		}
		if (text !== undefined && text !== null) {
			el.textContent = String(text);
		}
		return el;
	}

	function hideBanner() {
		if (bannerEl) {
			bannerEl.hidden = true;
		}
	}

	function showBanner() {
		if (!enabled) {
			return;
		}
		if (!bannerEl) {
			buildBanner();
		}
		if (bannerEl) {
			bannerEl.hidden = false;
		}
	}

	function syncModalSwitches() {
		if (functionalSwitchEl) {
			functionalSwitchEl.setAttribute(
				"aria-checked",
				state.decided && state.functional ? "true" : "false"
			);
		}
		if (analyticsSwitchEl) {
			analyticsSwitchEl.setAttribute(
				"aria-checked",
				state.decided && state.analytics ? "true" : "false"
			);
		}
	}

	function getFocusableElements(container) {
		if (!container) {
			return [];
		}
		var nodes = container.querySelectorAll(
			'a[href], button:not([disabled]), summary, [tabindex]:not([tabindex="-1"])'
		);
		var result = [];
		for (var i = 0; i < nodes.length; i += 1) {
			if (!nodes[i].hidden && nodes[i].offsetParent !== null) {
				result.push(nodes[i]);
			}
		}
		return result;
	}

	function closePreferences() {
		if (!modalBackdropEl || modalBackdropEl.hidden) {
			return;
		}
		modalBackdropEl.hidden = true;
		doc.removeEventListener("keydown", handleModalKeydown, true);
		if (lastFocusedEl && typeof lastFocusedEl.focus === "function") {
			try {
				lastFocusedEl.focus();
			} catch (_err) {
				// Ignore focus errors if trigger was removed from DOM.
			}
		}
		lastFocusedEl = null;
	}

	function handleModalKeydown(event) {
		if (!modalBackdropEl || modalBackdropEl.hidden) {
			return;
		}
		if (event.key === "Escape") {
			event.preventDefault();
			closePreferences();
			return;
		}
		if (event.key === "Tab") {
			var focusable = getFocusableElements(modalEl);
			if (!focusable.length) {
				event.preventDefault();
				return;
			}
			var first = focusable[0];
			var last = focusable[focusable.length - 1];
			if (event.shiftKey) {
				if (doc.activeElement === first || !modalEl.contains(doc.activeElement)) {
					event.preventDefault();
					last.focus();
				}
			} else if (
				doc.activeElement === last ||
				!modalEl.contains(doc.activeElement)
			) {
				event.preventDefault();
				first.focus();
			}
		}
	}

	function createPolicyLink(className) {
		if (!privacyPolicyUrl) {
			return null;
		}
		var link = createEl("a", className || "ism-cc-link", "Privacy Policy");
		link.href = privacyPolicyUrl;
		link.target = "_blank";
		link.rel = "noopener noreferrer";
		return link;
	}

	function buildBanner() {
		if (bannerEl || !doc.body) {
			return;
		}
		var banner = createEl("section", "ism-cc-banner");
		banner.setAttribute("role", "region");
		banner.setAttribute("aria-label", "Cookie consent notice");
		banner.setAttribute("data-ism-cookie-banner", "1");

		var inner = createEl("div", "ism-cc-banner__inner");
		var copy = createEl("div", "ism-cc-banner__copy");
		copy.appendChild(createEl("h2", "ism-cc-banner__title", "Cookie Preferences"));
		copy.appendChild(createEl("p", "ism-cc-banner__text", bannerText));

		var meta = createEl("div", "ism-cc-banner__meta");
		var policyLink = createPolicyLink("ism-cc-link");
		if (policyLink) {
			meta.appendChild(policyLink);
		}
		if (gpcDetected) {
			meta.appendChild(
				createEl(
					"span",
					"ism-cc-gpc",
					"Global Privacy Control detected — optional cookies default off"
				)
			);
		}
		if (meta.childNodes.length > 0) {
			copy.appendChild(meta);
		}

		var actions = createEl("div", "ism-cc-banner__actions");

		var rejectBtn = createEl(
			"button",
			"ism-cc-btn ism-cc-btn--secondary",
			"Reject Non-Essential"
		);
		rejectBtn.type = "button";
		rejectBtn.addEventListener("click", function () {
			saveConsent({
				action: "reject_non_essential",
				functional: false,
				analytics: false,
			});
		});

		var customizeBtn = createEl(
			"button",
			"ism-cc-btn ism-cc-btn--ghost",
			"Customize"
		);
		customizeBtn.type = "button";
		customizeBtn.addEventListener("click", function () {
			openPreferences();
		});

		var acceptBtn = createEl(
			"button",
			"ism-cc-btn ism-cc-btn--primary",
			"Accept All"
		);
		acceptBtn.type = "button";
		acceptBtn.addEventListener("click", function () {
			saveConsent({
				action: "accept_all",
				functional: true,
				analytics: true,
			});
		});

		actions.appendChild(rejectBtn);
		actions.appendChild(customizeBtn);
		actions.appendChild(acceptBtn);

		inner.appendChild(copy);
		inner.appendChild(actions);
		banner.appendChild(inner);
		doc.body.appendChild(banner);
		bannerEl = banner;
	}

	function createSwitchControl(id, labelText) {
		var sw = createEl("button", "ism-cc-switch");
		sw.type = "button";
		sw.id = id;
		sw.setAttribute("role", "switch");
		sw.setAttribute("aria-checked", "false");
		sw.setAttribute("aria-label", labelText);
		sw.addEventListener("click", function () {
			var next = sw.getAttribute("aria-checked") !== "true";
			sw.setAttribute("aria-checked", next ? "true" : "false");
		});
		return sw;
	}

	function buildInventoryTable() {
		var details = createEl("details", "ism-cc-details");
		var summary = createEl("summary", "ism-cc-details__summary", "Cookie Details");
		details.appendChild(summary);

		var wrap = createEl("div", "ism-cc-table-wrap");
		var table = createEl("table", "ism-cc-table");
		var thead = createEl("thead");
		var headRow = createEl("tr");
		var headers = ["Cookie / Service", "Category", "Purpose", "Retention"];
		for (var i = 0; i < headers.length; i += 1) {
			headRow.appendChild(createEl("th", "", headers[i]));
		}
		thead.appendChild(headRow);
		table.appendChild(thead);

		var tbody = createEl("tbody");
		if (cookieInventory.length === 0) {
			var emptyRow = createEl("tr");
			var emptyCell = createEl(
				"td",
				"",
				"Only strictly necessary first-party session and security cookies are active."
			);
			emptyCell.colSpan = 4;
			emptyRow.appendChild(emptyCell);
			tbody.appendChild(emptyRow);
		} else {
			for (var j = 0; j < cookieInventory.length; j += 1) {
				var item = cookieInventory[j] || {};
				var tr = createEl("tr");
				tr.appendChild(createEl("td", "", cleanStr(item.name) || "—"));
				tr.appendChild(createEl("td", "", cleanStr(item.category) || "Essential"));
				tr.appendChild(createEl("td", "", cleanStr(item.purpose) || "—"));
				tr.appendChild(createEl("td", "", cleanStr(item.duration || item.retention) || "—"));
				tbody.appendChild(tr);
			}
		}
		table.appendChild(tbody);
		wrap.appendChild(table);
		details.appendChild(wrap);
		return details;
	}

	function buildModal() {
		if (modalBackdropEl || !doc.body) {
			return;
		}
		var backdrop = createEl("div", "ism-cc-modal-backdrop");
		backdrop.hidden = true;
		backdrop.addEventListener("click", function (event) {
			if (event.target === backdrop) {
				closePreferences();
			}
		});

		var dialog = createEl("div", "ism-cc-modal");
		dialog.setAttribute("role", "dialog");
		dialog.setAttribute("aria-modal", "true");
		dialog.setAttribute("aria-labelledby", "ism-cc-modal-title");
		dialog.setAttribute("data-ism-cookie-modal", "1");

		var header = createEl("div", "ism-cc-modal__header");
		var title = createEl("h2", "ism-cc-modal__title", "Cookie Settings");
		title.id = "ism-cc-modal-title";

		var closeBtn = createEl("button", "ism-cc-modal__close", "\u00d7");
		closeBtn.type = "button";
		closeBtn.setAttribute("aria-label", "Close cookie settings");
		closeBtn.addEventListener("click", closePreferences);

		header.appendChild(title);
		header.appendChild(closeBtn);
		dialog.appendChild(header);

		dialog.appendChild(createEl("p", "ism-cc-modal__summary", policySummary));

		var meta = createEl("div", "ism-cc-banner__meta");
		var policyLink = createPolicyLink("ism-cc-link");
		if (policyLink) {
			meta.appendChild(policyLink);
		}
		if (gpcDetected) {
			meta.appendChild(
				createEl(
					"span",
					"ism-cc-gpc",
					"Global Privacy Control signal detected"
				)
			);
		}
		if (meta.childNodes.length > 0) {
			dialog.appendChild(meta);
		}

		var categories = createEl("div", "ism-cc-categories");

		// Essential (locked)
		var essentialCard = createEl("div", "ism-cc-category");
		var essentialInfo = createEl("div", "ism-cc-category__info");
		essentialInfo.appendChild(
			createEl("div", "ism-cc-category__name", "Strictly Necessary (Essential)")
		);
		essentialInfo.appendChild(
			createEl(
				"p",
				"ism-cc-category__desc",
				"Required for portal sign-in, security protection, cookie preference storage, and payment processing."
			)
		);
		essentialCard.appendChild(essentialInfo);
		essentialCard.appendChild(
			createEl("span", "ism-cc-badge ism-cc-badge--essential", "Always Active")
		);
		categories.appendChild(essentialCard);

		// Functional (default off)
		var functionalCard = createEl("div", "ism-cc-category");
		var functionalInfo = createEl("div", "ism-cc-category__info");
		functionalInfo.appendChild(
			createEl("div", "ism-cc-category__name", "Functional")
		);
		functionalInfo.appendChild(
			createEl(
				"p",
				"ism-cc-category__desc",
				"Remembers optional interface preferences to streamline future visits."
			)
		);
		functionalSwitchEl = createSwitchControl(
			"ism-cc-switch-functional",
			"Allow functional cookies"
		);
		functionalCard.appendChild(functionalInfo);
		functionalCard.appendChild(functionalSwitchEl);
		categories.appendChild(functionalCard);

		// Analytics (default off)
		var analyticsCard = createEl("div", "ism-cc-category");
		var analyticsInfo = createEl("div", "ism-cc-category__info");
		analyticsInfo.appendChild(
			createEl("div", "ism-cc-category__name", "Analytics")
		);
		analyticsInfo.appendChild(
			createEl(
				"p",
				"ism-cc-category__desc",
				"Helps us measure portal reliability and improve the customer booking experience."
			)
		);
		analyticsSwitchEl = createSwitchControl(
			"ism-cc-switch-analytics",
			"Allow analytics cookies"
		);
		analyticsCard.appendChild(analyticsInfo);
		analyticsCard.appendChild(analyticsSwitchEl);
		categories.appendChild(analyticsCard);

		dialog.appendChild(categories);
		dialog.appendChild(buildInventoryTable());

		var actions = createEl("div", "ism-cc-modal__actions");

		var rejectBtn = createEl(
			"button",
			"ism-cc-btn ism-cc-btn--secondary",
			"Reject Non-Essential"
		);
		rejectBtn.type = "button";
		rejectBtn.addEventListener("click", function () {
			saveConsent({
				action: "reject_non_essential",
				functional: false,
				analytics: false,
			});
		});

		var saveBtn = createEl(
			"button",
			"ism-cc-btn ism-cc-btn--ghost",
			"Save Preferences"
		);
		saveBtn.type = "button";
		saveBtn.addEventListener("click", function () {
			var functionalOn =
				functionalSwitchEl &&
				functionalSwitchEl.getAttribute("aria-checked") === "true";
			var analyticsOn =
				analyticsSwitchEl &&
				analyticsSwitchEl.getAttribute("aria-checked") === "true";
			saveConsent({
				action: "customize",
				functional: Boolean(functionalOn),
				analytics: Boolean(analyticsOn),
			});
		});

		var acceptBtn = createEl(
			"button",
			"ism-cc-btn ism-cc-btn--primary",
			"Accept All"
		);
		acceptBtn.type = "button";
		acceptBtn.addEventListener("click", function () {
			saveConsent({
				action: "accept_all",
				functional: true,
				analytics: true,
			});
		});

		actions.appendChild(rejectBtn);
		actions.appendChild(saveBtn);
		actions.appendChild(acceptBtn);
		dialog.appendChild(actions);

		backdrop.appendChild(dialog);
		doc.body.appendChild(backdrop);
		modalBackdropEl = backdrop;
		modalEl = dialog;
	}

	function openPreferences() {
		if (!enabled) {
			return;
		}
		if (!modalBackdropEl) {
			buildModal();
		}
		if (!modalBackdropEl) {
			return;
		}
		lastFocusedEl = doc.activeElement;
		syncModalSwitches();
		modalBackdropEl.hidden = false;
		doc.addEventListener("keydown", handleModalKeydown, true);
		var focusable = getFocusableElements(modalEl);
		if (focusable.length > 0) {
			focusable[0].focus();
		}
	}

	function saveConsent(options) {
		var opts = options && typeof options === "object" ? options : {};
		var rawAction = cleanStr(opts.action) || "customize";
		var action =
			rawAction === "accept_all" ||
			rawAction === "reject_non_essential" ||
			rawAction === "customize" ||
			rawAction === "withdraw"
				? rawAction
				: "customize";

		var functional = false;
		var analytics = false;
		if (action === "accept_all") {
			functional = true;
			analytics = true;
		} else if (action === "reject_non_essential" || action === "withdraw") {
			functional = false;
			analytics = false;
		} else {
			functional = Boolean(opts.functional);
			analytics = Boolean(opts.analytics);
		}

		var cid = CID_PATTERN.test(state.consentId)
			? state.consentId
			: generateConsentId();
		var ts = Math.floor(Date.now() / 1000);
		var record = {
			v: policyVersion,
			cid: cid,
			e: 1,
			f: functional ? 1 : 0,
			a: analytics ? 1 : 0,
			ts: ts,
		};

		state.decided = true;
		state.essential = true;
		state.functional = functional;
		state.analytics = analytics;
		state.consentId = cid;
		state.timestamp = ts;

		writeConsentCookie(cookieName, record, ttlDays);
		hideBanner();
		closePreferences();
		notifyChange();

		if (typeof global.fetch !== "function") {
			return Promise.resolve(getStateSnapshot());
		}

		var headers = {
			"Content-Type": "application/json",
			Accept: "application/json",
		};
		var csrfToken = readCsrfToken();
		if (csrfToken) {
			headers["X-Frappe-CSRF-Token"] = csrfToken;
		}

		return global
			.fetch(SAVE_ENDPOINT, {
				method: "POST",
				credentials: "same-origin",
				headers: headers,
				body: JSON.stringify({
					action: action,
					functional: functional,
					analytics: analytics,
					surface: surface,
					gpc_signal: gpcDetected,
				}),
			})
			.then(function (response) {
				if (!response || !response.ok) {
					return null;
				}
				return response.json().catch(function () {
					return null;
				});
			})
			.then(function (payload) {
				var result = payload && payload.message ? payload.message : payload;
				if (!result || !(result.success || result.ok)) {
					return getStateSnapshot();
				}
				var serverConsent = parseConsentRecord(
					result.consent,
					policyVersion,
					ttlDays
				);
				var serverCid = cleanStr(
					result.consent_id ||
						(result.consent && (result.consent.cid || result.consent.consent_id))
				);
				if (serverConsent) {
					var changed =
						serverConsent.cid !== state.consentId ||
						Boolean(serverConsent.f === 1) !== state.functional ||
						Boolean(serverConsent.a === 1) !== state.analytics;
					state.consentId = serverConsent.cid;
					state.functional = serverConsent.f === 1;
					state.analytics = serverConsent.a === 1;
					state.timestamp = serverConsent.ts;
					writeConsentCookie(cookieName, serverConsent, ttlDays);
					if (changed) {
						notifyChange();
					}
				} else if (CID_PATTERN.test(serverCid) && serverCid !== state.consentId) {
					state.consentId = serverCid;
					record.cid = serverCid;
					writeConsentCookie(cookieName, record, ttlDays);
					notifyChange();
				}
				return getStateSnapshot();
			})
			.catch(function () {
				return getStateSnapshot();
			});
	}

	function bindDelegatedTriggers() {
		doc.addEventListener("click", function (event) {
			var target = event.target;
			if (!target || typeof target.closest !== "function") {
				return;
			}
			var trigger = target.closest("[data-ism-cookie-settings]");
			if (trigger) {
				event.preventDefault();
				openPreferences();
			}
		});
	}

	function initUi() {
		bindDelegatedTriggers();
		if (enabled && !state.decided) {
			showBanner();
		}
	}

	global.ISMCookieConsent = {
		getState: getStateSnapshot,
		hasConsent: hasConsent,
		onChange: onChange,
		runWhenConsented: runWhenConsented,
		openPreferences: openPreferences,
		save: saveConsent,
	};

	if (doc.readyState === "loading") {
		doc.addEventListener("DOMContentLoaded", initUi);
	} else {
		initUi();
	}
})(window, document);
