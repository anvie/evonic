/* General pane: loads values, populates model selects, wires theme +
 * composite/guarded saves. Everything else auto-saves via AutoSave. */

window.settingsGeneral = {
    _bound: false,
    _systemSchemeListener: null,

    async init() {
        const pane = document.getElementById("section-general");
        if (!pane) return;
        pane.dataset.loading = "1";

        // Theme reflects local preference instantly, no fetch needed
        this._updateThemeButtons(EvTheme.get().mode);
        this._renderPresets();

        try {
            const [general, models, defaultModel, classifier, cmpModel, decisionProfiles, decisionDefaults] = await Promise.all([
                apiGet("/api/settings/general"),
                ModelsCache.get(),
                apiGet("/api/settings/default-model").catch(() => null),
                apiGet("/api/settings/task-classifier").catch(() => null),
                apiGet("/api/settings/cmp-model").catch(() => null),
                apiGet("/api/admin/decision-profiles").catch(() => ({profiles: []})),
                apiGet("/api/admin/decision-default-models").catch(() => ({model_ids: []})),
            ]);
            if (!general || general.error) {
                throw new Error((general && general.error) || "Failed to load settings");
            }
            this._fill(general);
            const vision = this._getVisionChain();
            if (vision) {
                vision.setModels(models);
                vision.setValue({
                    mainId: general.vision_model_id || "",
                    fallbackIds: Array.isArray(general.vision_fallback_model_ids)
                        ? general.vision_fallback_model_ids
                        : [general.vision_fallback_model_id, general.vision_fallback_model_2_id],
                });
            }
            const chain = this._getModelChain();
            if (chain) {
                chain.setModels(models);
                chain.setValue({
                    mainId: defaultModel && defaultModel.model ? defaultModel.model.id : "",
                    fallbackIds: Array.isArray(general.default_model_fallback_ids)
                        ? general.default_model_fallback_ids
                        : (general.default_model_fallback_id ? [general.default_model_fallback_id] : []),
                });
            }
            const kbChain = this._getKbOrganizerChain();
            if (kbChain) {
                kbChain.setModels(models);
                kbChain.setValue({
                    mainId: general.kb_organizer_model_id || "",
                    fallbackIds: general.kb_organizer_fallback_model_ids || [],
                });
            }
            const decisionChain = this._getDecisionChain();
            if (decisionChain) {
                decisionChain.setModels(models);
                const [mainId, ...fallbackIds] = decisionDefaults.model_ids || [];
                decisionChain.setValue({ mainId: mainId || "", fallbackIds });
            }
            await this._loadTwoFactorAuth();
            await this._loadEvonetJoin();
            this._populateModelSelects(models, {
                classifierModelId: classifier ? classifier.model_id || "" : "",
                cmpModelId: cmpModel ? cmpModel.model_id || "" : "",
                taskDecisionProfile: this._profile(decisionProfiles.profiles, "agent.task_complexity"),
                cmpDecisionProfile: this._profile(decisionProfiles.profiles, "cmp.path_route"),
                taskRelevanceProfile: this._profile(decisionProfiles.profiles, "agent.task_relevance"),
            });
            const clsToggle = document.getElementById("task-classifier-toggle");
            if (clsToggle && classifier) clsToggle.checked = !!classifier.enabled;
        } catch (e) {
            console.error("settingsGeneral.init failed:", e);
            if (window.toast) toast.show("Failed to load settings: " + e.message, "error");
        } finally {
            delete pane.dataset.loading;
        }

        if (!this._bound) {
            this._bound = true;
            this._registerSpecialSaves();
            AutoSave.bind(pane);
            this._bindTwoFactorAuth();
            this._bindEvonetJoin();
            // Repopulate model selects when the Models pane changes anything
            document.addEventListener("models:changed", async () => {
                const models = await ModelsCache.get();
                this._populateModelSelects(models, this._currentSelectValues());
            });
        }
    },

    _fill(s) {
        const set = (id, v) => {
            const el = document.getElementById(id);
            if (el) {
                el.value = v;
                el._lastSaved = v;
            }
        };
        const check = (id, v) => {
            const el = document.getElementById(id);
            if (el) el.checked = !!v;
        };
        set("agent-timeout-retries-input", s.agent_timeout_retries);
        set("llm-max-retries-input", s.llm_max_retries);
        set("max-concurrent-per-agent-input", s.max_concurrent_llm_per_agent);
        set("max-concurrent-per-model-input", s.max_concurrent_llm_per_model);
        set("max-concurrent-llm-global-input", s.max_concurrent_llm_global);
        set("agent-queue-workers-input", s.agent_queue_workers);
        set("max-tool-iterations-input", s.max_tool_iterations);
        set("max-goal-nudges-input", s.max_goal_nudges);
        set("agent-sidebar-limit-input", s.agent_sidebar_limit);
        set("kb-organizer-nightly-time-input", s.kb_organizer_nightly_time);
        check("public-history-toggle", s.public_history);
        check("long-running-guard-toggle", s.long_running_guard_enabled);
        check("root-fs-scan-guard-toggle", s.root_fs_scan_guard_enabled);
        check("polling-guard-toggle", s.polling_guard_enabled);
        check("message-wrapper-toggle", s.message_wrapper_enabled);
        check("whatsapp-safe-delivery-toggle", s.whatsapp_safe_delivery_enabled);
        check("whatsapp-natural-formatting-toggle", s.whatsapp_natural_formatting_enabled);
        set("whatsapp-pool-window-input", s.whatsapp_pool_window_seconds);
        set("whatsapp-min-send-interval-input", s.whatsapp_min_send_interval_seconds);
        set("whatsapp-typing-speed-input", s.whatsapp_typing_chars_per_second);
        set("whatsapp-max-typing-delay-input", s.whatsapp_max_typing_delay_seconds);
        set("whatsapp-outbound-limit-input", s.whatsapp_max_outbound_per_minute);
        document.querySelectorAll('#group-attachment-protection [data-setting-key]').forEach(el => {
            set(el.id, s[el.dataset.settingKey]);
        });
    },

    async _loadTwoFactorAuth() {
        const toggle = document.getElementById("two-factor-auth-toggle");
        const status = document.getElementById("two-factor-auth-status");
        const description = document.getElementById("two-factor-auth-description");
        if (!toggle) return;
        const data = await apiGet("/api/settings/two-factor-auth");
        if (!data || !data.success) throw new Error((data && data.error) || "Failed to load two-factor authentication");
        toggle.checked = !!data.enabled;
        toggle.dataset.lastSaved = data.stored_enabled ? "1" : "0";
        toggle.disabled = !!data.env_override;
        if (data.env_override) {
            if (status) status.textContent = "Controlled by ENABLE_2FA";
            if (description) description.textContent = "ENABLE_2FA is set, so its value overrides this saved setting. Remove the environment variable to manage 2FA here.";
        } else if (data.enabled && !data.configured) {
            if (status) status.textContent = "Setup required at next login";
        } else if (status) {
            status.textContent = "";
        }
    },

    _bindTwoFactorAuth() {
        const toggle = document.getElementById("two-factor-auth-toggle");
        if (!toggle || toggle.dataset.bound) return;
        toggle.dataset.bound = "1";
        toggle.addEventListener("change", async () => {
            const status = document.getElementById("two-factor-auth-status");
            const previous = toggle.dataset.lastSaved === "1";
            if (status) status.textContent = "Saving…";
            try {
                const data = await apiPut("/api/settings/two-factor-auth", {enabled: toggle.checked});
                if (!data || !data.success) throw new Error((data && data.error) || "Failed to save");
                toggle.checked = !!data.enabled;
                toggle.dataset.lastSaved = data.stored_enabled ? "1" : "0";
                if (status) status.textContent = data.env_override ? "Controlled by ENABLE_2FA" : "Saved";
            } catch (error) {
                toggle.checked = previous;
                if (status) status.textContent = "Failed to save";
                if (window.toast) toast.show(error.message, "error");
            }
        });
    },

    _evonetJoin: {token: "", serverUrl: ""},

    _evonetJoinSnippets(token) {
        const url = this._evonetJoin.serverUrl;
        const script = "https://raw.githubusercontent.com/anvie/evonic/main/evonet/scripts/install.sh";
        return {
            oneliner: "curl -fsSL " + script + " | sh -s -- --server " + url + " --token " + token,
            ansible: [
                "- name: Install Evonet and join Evonic",
                "  ansible.builtin.shell: |",
                "    curl -fsSL " + script + " | sh -s -- --yes",
                "  environment:",
                "    EVONET_SERVER: " + url,
                "    EVONET_JOIN_TOKEN: \"{{ evonet_join_token }}\"",
                "  become: true",
            ].join("\n"),
        };
    },

    _renderEvonetJoin() {
        const {token} = this._evonetJoin;
        const input = document.getElementById("evonet-join-token");
        if (input) input.value = token;
        const masked = this._evonetJoinSnippets("ejt_••••••••");
        const one = document.getElementById("evonet-join-snippet-oneliner");
        const ans = document.getElementById("evonet-join-snippet-ansible");
        if (one) one.textContent = masked.oneliner;
        if (ans) ans.textContent = masked.ansible;
    },

    async _loadEvonetJoin() {
        const toggle = document.getElementById("evonet-join-toggle");
        if (!toggle) return;
        const data = await apiGet("/api/settings/evonet-join");
        if (!data || data.error) throw new Error((data && data.error) || "Failed to load Evonet join token");
        this._evonetJoin = {token: data.token, serverUrl: data.server_url};
        toggle.checked = !!data.enabled;
        const details = document.getElementById("evonet-join-details");
        if (details) details.classList.toggle("hidden", !data.enabled);
        this._renderEvonetJoin();
    },

    _bindEvonetJoin() {
        const toggle = document.getElementById("evonet-join-toggle");
        if (!toggle || toggle.dataset.bound) return;
        toggle.dataset.bound = "1";
        const status = document.getElementById("evonet-join-status");
        const details = document.getElementById("evonet-join-details");
        const copy = async (text) => {
            try {
                await navigator.clipboard.writeText(text);
                if (window.toast) toast.show("Copied", "success");
            } catch (e) {
                if (window.toast) toast.show("Copy failed", "error");
            }
        };
        toggle.addEventListener("change", async () => {
            const previous = !toggle.checked;
            if (status) status.textContent = "Saving…";
            try {
                const data = await apiPut("/api/settings/evonet-join", {enabled: toggle.checked});
                if (!data || !data.success) throw new Error((data && data.error) || "Failed to save");
                if (details) details.classList.toggle("hidden", !data.enabled);
                if (status) status.textContent = "Saved";
            } catch (error) {
                toggle.checked = previous;
                if (status) status.textContent = "Failed to save";
                if (window.toast) toast.show(error.message, "error");
            }
        });
        document.getElementById("evonet-join-show").addEventListener("click", (e) => {
            const input = document.getElementById("evonet-join-token");
            const hidden = input.type === "password";
            input.type = hidden ? "text" : "password";
            e.target.textContent = hidden ? "Hide" : "Show";
        });
        document.getElementById("evonet-join-copy").addEventListener("click", () => copy(this._evonetJoin.token));
        document.querySelectorAll("[data-evonet-copy]").forEach((btn) => {
            btn.addEventListener("click", () => {
                const real = this._evonetJoinSnippets(this._evonetJoin.token);
                copy(btn.dataset.evonetCopy.endsWith("ansible") ? real.ansible : real.oneliner);
            });
        });
        document.getElementById("evonet-join-regenerate").addEventListener("click", async () => {
            if (!(await showConfirm({
                title: "Regenerate Join Token",
                message: "Regenerate the join token? Scripts using the old token will stop working. Workplaces that already joined are not affected.",
                confirmText: "Regenerate",
                danger: true,
            }))) return;
            try {
                const data = await apiPost("/api/settings/evonet-join/regenerate", {});
                if (!data || !data.success) throw new Error((data && data.error) || "Failed to regenerate");
                this._evonetJoin.token = data.token;
                this._renderEvonetJoin();
                if (window.toast) toast.show("Join token regenerated", "success");
            } catch (error) {
                if (window.toast) toast.show(error.message, "error");
            }
        });
    },

    /* ---- Default model chain (ModelChain component) ---- */
    _modelChain: null,

    _getModelChain() {
        if (this._modelChain) return this._modelChain;
        const root = document.getElementById("default-model-chain");
        if (!root || !window.ModelChain) return null;
        this._modelChain = new ModelChain(root, {
            eligible: (model) => !!model.enabled,
            onSave: async ({ mainId, fallbackIds }) => {
                const res = await apiPost("/api/settings/batch", {
                    settings: { default_model_id: mainId, default_model_fallback_ids: fallbackIds },
                });
                if (!res || res.success === false) throw new Error((res && res.error) || "Save failed");
                if (res.errors && res.errors.length) throw new Error(res.errors.join("; "));
                const r = res.results || {};
                return {
                    mainId: r.default_model_id || mainId,
                    fallbackIds: Array.isArray(r.default_model_fallback_ids)
                        ? r.default_model_fallback_ids : fallbackIds,
                };
            },
        });
        return this._modelChain;
    },

    _visionChain: null,

    _getVisionChain() {
        if (this._visionChain) return this._visionChain;
        const root = document.getElementById("vision-model-chain");
        if (!root || !window.ModelChain) return null;
        this._visionChain = new ModelChain(root, {
            mainLabel: "Primary",
            mainEmptyText: "Auto-detect (first vision-capable model)",
            requireMain: false,
            eligible: (model) => !!model.enabled && !!model.vision_supported,
            ineligibleLabel: "No vision",
            onSave: async ({ mainId, fallbackIds }) => {
                const res = await apiPost("/api/settings/batch", {
                    settings: { vision_model_id: mainId, vision_fallback_model_ids: fallbackIds },
                });
                if (!res || res.success === false) throw new Error((res && res.error) || "Save failed");
                if (res.errors && res.errors.length) throw new Error(res.errors.join("; "));
                const r = res.results || {};
                return {
                    mainId: "vision_model_id" in r ? r.vision_model_id : mainId,
                    fallbackIds: Array.isArray(r.vision_fallback_model_ids)
                        ? r.vision_fallback_model_ids : fallbackIds,
                };
            },
        });
        return this._visionChain;
    },

    _decisionChain: null,

    _getDecisionChain() {
        if (this._decisionChain) return this._decisionChain;
        const root = document.getElementById("decision-model-chain");
        if (!root || !window.ModelChain) return null;
        this._decisionChain = new ModelChain(root, {
            requireMain: false,
            mainEmptyText: "Not set",
            // Only decision models belong in this chain; without it the picker
            // lists chat LLMs that can never be selected.
            kind: "decision",
            eligible: (model) => !!model.enabled && model.type === "decision",
            ineligibleLabel: "Not a decision model",
            onSave: async ({ mainId, fallbackIds }) => {
                const res = await apiPut("/api/admin/decision-default-models", {
                    model_ids: [mainId, ...fallbackIds].filter(Boolean),
                });
                if (!res || res.success === false) {
                    const err = res && res.error;
                    throw new Error((err && err.message) || "Save failed");
                }
                const [savedMain, ...savedFallbacks] = res.model_ids || [];
                return { mainId: savedMain || "", fallbackIds: savedFallbacks };
            },
        });
        return this._decisionChain;
    },

    _kbOrganizerChain: null,

    _getKbOrganizerChain() {
        if (this._kbOrganizerChain) return this._kbOrganizerChain;
        const root = document.getElementById("kb-organizer-model-chain");
        if (!root || !window.ModelChain) return null;
        this._kbOrganizerChain = new ModelChain(root, {
            mainLabel: "Organizer",
            mainEmptyText: "Agent's own model",
            requireMain: false,
            eligible: (model) => !!model.enabled,
            onSave: async ({ mainId, fallbackIds }) => {
                const res = await apiPost("/api/settings/batch", {
                    settings: {
                        kb_organizer_model_id: mainId,
                        kb_organizer_fallback_model_ids: fallbackIds,
                    },
                });
                if (!res || res.success === false) throw new Error((res && res.error) || "Save failed");
                if (res.errors && res.errors.length) throw new Error(res.errors.join("; "));
                const r = res.results || {};
                return {
                    mainId: "kb_organizer_model_id" in r ? r.kb_organizer_model_id : mainId,
                    fallbackIds: Array.isArray(r.kb_organizer_fallback_model_ids)
                        ? r.kb_organizer_fallback_model_ids : fallbackIds,
                };
            },
        });
        return this._kbOrganizerChain;
    },

    _profile(profiles, key) {
        return (profiles || []).find((profile) => profile.profile_key === key) || null;
    },

    _currentSelectValues() {
        const val = (id) => {
            const el = document.getElementById(id);
            return el ? el.value : "";
        };
        return {
            classifierModelId: val("task-classifier-model-select"),
            cmpModelId: val("cmp-model-select"),
            taskDecisionProfile: this._profileFromSelect("agent.task_complexity", "task-classifier-decision-model-select"),
            cmpDecisionProfile: this._profileFromSelect("cmp.path_route", "cmp-decision-model-select"),
            taskRelevanceProfile: this._profileFromSelect("agent.task_relevance", "task-relevance-decision-model-select"),
        };
    },

    _profileFromSelect(key, selectId) {
        const select = document.getElementById(selectId);
        return {
            profile_key: key,
            primary_model_id: select ? select.value : "",
            enabled: !!(select && select.value),
            mode: select && select.value ? "enforce" : "off",
        };
    },

    _populateModelSelects(models, current) {
        const fill = (id, list, selectedId, emptyLabel, kind) => {
            const el = document.getElementById(id);
            if (!el) return;
            if (list.length === 0) {
                el.innerHTML =
                    '<option value="">No models configured — add one in the Models section</option>';
                return;
            }
            ui.populateModelSelect(el, list, {
                selectedValue: selectedId || "",
                emptyLabel: emptyLabel,
                kind: kind,
            });
        };

        const enabled = models.filter((m) => m.enabled);
        const decisionCompatible = enabled.filter((model) => model.type === "decision");
        fill(
            "task-classifier-decision-model-select",
            decisionCompatible,
            current.taskDecisionProfile && current.taskDecisionProfile.primary_model_id,
            "Use legacy Task Classifier",
            "decision",
        );
        fill(
            "cmp-decision-model-select",
            decisionCompatible,
            current.cmpDecisionProfile && current.cmpDecisionProfile.primary_model_id,
            "Use legacy CMP classifier",
            "decision",
        );
        fill(
            "task-relevance-decision-model-select",
            decisionCompatible,
            current.taskRelevanceProfile && current.taskRelevanceProfile.primary_model_id,
            "Never clear tasks automatically",
            "decision",
        );
        const chain = this._getModelChain();
        if (chain) chain.setModels(models);
        const vision = this._getVisionChain();
        if (vision) vision.setModels(models);
        const kbChain = this._getKbOrganizerChain();
        if (kbChain) kbChain.setModels(models);
        const decisionChain = this._getDecisionChain();
        if (decisionChain) decisionChain.setModels(models);
        fill(
            "task-classifier-model-select",
            models,
            current.classifierModelId,
            "Use default model",
        );
        fill(
            "cmp-model-select",
            models,
            current.cmpModelId,
            "Use Task Classifier model",
        );
    },

    _registerSpecialSaves() {
        // Task classifier: composite PUT — always send both fields together
        const saveClassifier = async () => {
            const toggle = document.getElementById("task-classifier-toggle");
            const select = document.getElementById("task-classifier-model-select");
            const res = await apiPut("/api/settings/task-classifier", {
                enabled: toggle ? toggle.checked : true,
                model_id: select ? select.value : "",
            });
            if (!res || !res.success) {
                throw new Error((res && res.error) || "Save failed");
            }
        };
        AutoSave.registerHandler("task_classifier_enabled", saveClassifier);
        AutoSave.registerHandler("task_classifier_model_id", saveClassifier);

        // CMP path-detection model
        AutoSave.registerHandler("cmp_model_id", async () => {
            const select = document.getElementById("cmp-model-select");
            const res = await apiPut("/api/settings/cmp-model", {
                model_id: select ? select.value : "",
            });
            if (!res || !res.success) {
                throw new Error((res && res.error) || "Save failed");
            }
        });

        const saveBuiltinDecisionProfile = async (profileKey, selectId) => {
            const select = document.getElementById(selectId);
            const current = await apiGet("/api/admin/decision-profiles/" + encodeURIComponent(profileKey));
            const profile = current && current.profile;
            if (!profile) throw new Error("Built-in Decision Profile is unavailable");
            const modelId = select ? select.value : "";
            const payload = {
                ...profile,
                revision: profile.revision,
                enabled: !!modelId,
                mode: modelId ? "enforce" : "off",
                primary_model_id: modelId || profile.primary_model_id,
            };
            const res = await apiPut("/api/admin/decision-profiles/" + encodeURIComponent(profileKey), payload);
            if (!res || !res.success) {
                const error = res && res.error;
                throw new Error((error && error.message) || "Save failed");
            }
        };
        const bindDecisionProfileSelect = (profileKey, selectId) => {
            const select = document.getElementById(selectId);
            if (!select) return;
            select.addEventListener("change", async () => {
                const row = select.closest(".setting-row");
                const status = row && row.querySelector(".save-status");
                if (status) status.textContent = "Saving…";
                try {
                    await saveBuiltinDecisionProfile(profileKey, selectId);
                    if (status) status.textContent = "Saved";
                } catch (error) {
                    // Restore the saved configuration after a rejected change.
                    const latest = await apiGet("/api/admin/decision-profiles/" + encodeURIComponent(profileKey)).catch(() => null);
                    if (latest && latest.profile) select.value = latest.profile.primary_model_id || "";
                    if (status) status.textContent = "Failed to save";
                    if (window.toast) toast.show(error.message, "error");
                }
            });
        };
        bindDecisionProfileSelect("agent.task_complexity", "task-classifier-decision-model-select");
        bindDecisionProfileSelect("cmp.path_route", "cmp-decision-model-select");
        bindDecisionProfileSelect("agent.task_relevance", "task-relevance-decision-model-select");

        // Public history: guarded by an explicit confirm modal when enabling
        AutoSave.registerGuard("public_history", (enabling) => {
            if (!enabling) return Promise.resolve(true);
            return new Promise((resolve) => {
                const modal = document.getElementById("public-history-confirm-modal");
                const confirmBtn = document.getElementById("public-history-confirm-btn");
                const cancelBtn = document.getElementById("public-history-cancel-btn");
                const done = (ok) => {
                    modal.classList.remove("active");
                    confirmBtn.onclick = cancelBtn.onclick = null;
                    resolve(ok);
                };
                confirmBtn.onclick = () => done(true);
                cancelBtn.onclick = () => done(false);
                modal.classList.add("active");
            });
        });
    },

    /* ---- Theme ---- */

    setTheme(theme) {
        EvTheme.set({ mode: theme });
        this._updateThemeButtons(theme);
        this._renderPresets();
        const seg = document.getElementById("theme-segmented");
        AutoSave.save("theme", theme, seg);
    },

    /** Pick a preset. Choosing one from the family that is not showing switches the mode so the change is visible
     *  (unless the mode is "system", which keeps following the OS). */
    setPreset(id) {
        const preset = EvTheme.PRESETS.find((p) => p.id === id);
        if (!preset) return;
        const opts = {};
        opts[preset.mode] = id;
        const mode = EvTheme.get().mode;
        if (mode !== "system" && mode !== preset.mode) opts.mode = preset.mode;
        EvTheme.set(opts);
        this._updateThemeButtons(EvTheme.get().mode);
        this._renderPresets();
    },

    _renderPresets() {
        const st = EvTheme.get();
        ["dark", "light"].forEach((family) => {
            const grid = document.getElementById("theme-presets-" + family);
            if (!grid) return;
            grid.innerHTML = EvTheme.PRESETS.filter((p) => p.mode === family)
                .map((p) => {
                    const sw = p.swatch;
                    const selected = st[family] === p.id;
                    const active = selected && st.isDark === (family === "dark");
                    return (
                        '<button type="button" class="theme-card' + (selected ? " selected" : "") + (active ? " active" : "") + '"' +
                        ' role="radio" aria-checked="' + selected + '" data-id="' + p.id + '"' +
                        ' onclick="settingsGeneral.setPreset(\'' + p.id + '\')" title="' + p.name + (selected && !active ? " (used in " + family + " mode)" : "") + '">' +
                        '<span class="theme-swatch" style="background:' + sw.bg + ';border-color:' + sw.border + '">' +
                        '<span class="theme-swatch-bar" style="background:' + sw.surface + ';border-color:' + sw.border + '">' +
                        '<i style="background:' + sw.text + '"></i><i style="background:' + sw.text + ';opacity:.45"></i></span>' +
                        '<span class="theme-swatch-dot" style="background:' + sw.accent + '"></span>' +
                        "</span>" +
                        '<span class="theme-card-name">' + p.name + "</span>" +
                        "</button>"
                    );
                })
                .join("");
        });
    },

    _updateThemeButtons(theme) {
        const seg = document.getElementById("theme-segmented");
        if (!seg) return;
        const buttons = Array.from(seg.querySelectorAll(".segmented-btn"));
        let index = 0;
        buttons.forEach((btn, i) => {
            const active = btn.dataset.value === theme;
            btn.classList.toggle("active", active);
            if (active) index = i;
        });
        const thumb = seg.querySelector(".segmented-thumb");
        if (thumb) thumb.style.transform = "translateX(" + index * 100 + "%)";
    },
};
