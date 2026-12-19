import { app } from "../../../scripts/app.js";
import { api } from "../../../scripts/api.js";

app.registerExtension({
    name: "FastLoad.Settings",
    async init() {
        let enabledInitialized = false;
        let extensionsInitialized = false;
        let aggressiveInitialized = false;
        app.ui.settings.addSetting({
            id: "FastLoad.EnabledFastLoad",
            category: ["FastLoad", "General", "Enabled FastLoad"],
            name: "Enabled FastLoad",
            type: "boolean",
            defaultValue: true,
            onChange: async (value) => {
                if (!enabledInitialized) {
                    enabledInitialized = true;
                    return;
                }
                try {
                    const response = await api.fetchApi("/fastload/config", {
                        method: "POST",
                        body: JSON.stringify({ enabled: value }),
                    });
                } catch (error) {
                    console.error("toggling error", error);
                }
            }
        });
        
        app.ui.settings.addSetting({
            id: "FastLoad.ImageMerge",
            category: ["FastLoad", "More Options", "Merge Image Fetches"],
            name: "Merge Image Fetches",
            type: "boolean",
            defaultValue: false,
            onChange(value) {
                if (window.FastLoadConfig) window.FastLoadConfig.setMergeEnabled(value);
            }
        });
        
        app.ui.settings.addSetting({
            id: "FastLoad.CacheExtensions",
            category: ["FastLoad", "More Options", "Cache Extensions"],
            name: "Cache Extensions",
            type: "boolean",
            defaultValue: true,
            tooltip: "Cache Extension Scripts (Available only when Aggressive Caching is enabled)",
            onChange: async (value) => {
                if (!extensionsInitialized) {
                    extensionsInitialized = true;
                    return;
                }
                try {
                    const response = await api.fetchApi("/fastload/config", {
                        method: "POST",
                        body: JSON.stringify({ ext_cache: value }),
                    });
                } catch (error) {
                    console.error("toggling error", error);
                }
            }
        });
        
        app.ui.settings.addSetting({
            id: "FastLoad.AggressiveCaching",
            category: ["FastLoad", "More Options", "Aggressive Caching"],
            name: "Aggressive Caching",
            type: "boolean",
            defaultValue: true,
            tooltip: "Maximize ComfyUI loading speed (experimental)",
            onChange: async (value) => {
                if (!aggressiveInitialized) {
                    aggressiveInitialized = true;
                    return;
                }
                try {
                    const response = await api.fetchApi("/fastload/config", {
                        method: "POST",
                        body: JSON.stringify({ max_cache: value }),
                    });
                } catch (error) {
                    console.error("toggling error", error);
                }
            }
        });
    }
});