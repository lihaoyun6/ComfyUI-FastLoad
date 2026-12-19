import { app } from "../../scripts/app.js";

const originalFetch = window.fetch;
const ImageSrcDescriptor = Object.getOwnPropertyDescriptor(HTMLImageElement.prototype, 'src');
const originalSetSrc = ImageSrcDescriptor.set;
const originalGetSrc = ImageSrcDescriptor.get;
const originalGetAttribute = Element.prototype.getAttribute; // 保存原始 getAttribute

const inflightFetches = new Map();
const objectUrlCache = new Map();
const objectUrlPromises = new Map();
const MAX_OBJECT_URLS = 100;

// 1. 全局配置状态机
window.FastLoadConfig = {
    imageMergeEnabled: app.ui.settings.getSettingValue("FastLoad.ImageMerge") ?? false,
    
    setMergeEnabled(enabled) {
        this.imageMergeEnabled = !!enabled;
        
        if (!this.imageMergeEnabled) {
            for (const objectUrl of objectUrlCache.values()) {
                URL.revokeObjectURL(objectUrl);
            }
            objectUrlCache.clear();
            objectUrlPromises.clear();
            inflightFetches.clear();
        }
    }
};

function canonicalizeUrl(urlStr) {
    try {
        const url = new URL(urlStr, window.location.origin);
        if (url.pathname === '/view' || url.pathname === '/api/view') {
            const params = new URLSearchParams(url.searchParams);
            params.sort();
            return `/api/view?${params.toString()}`;
        }
    } catch (e) {}
    return null;
}

// 2. 劫持 fetch
window.fetch = async function (input, init) {
    let urlStr = typeof input === 'string' ? input : (input instanceof Request ? input.url : null);

    // ComfyUI 前端请求 /object_info 时硬编码了 cache: "no-store", 改为 no-cache 以允许 ETag 304 复用
    if (init && init.cache === 'no-store' && urlStr && (!init.method || init.method.toUpperCase() === 'GET')) {
        try {
            const url = new URL(urlStr, window.location.origin);
            if (url.pathname === '/object_info' || url.pathname === '/api/object_info') {
                init = { ...init, cache: 'no-cache' };
            }
        } catch (e) {}
    }
    
    if (!window.FastLoadConfig.imageMergeEnabled) {
        return originalFetch.call(this, input, init);
    }
    
    if (!urlStr || (!urlStr.includes('/view') && !urlStr.includes('/api/view'))) {
        return originalFetch.call(this, input, init);
    }
    
    const canonical = canonicalizeUrl(urlStr);
    
    if (canonical && (!init || init.method === 'GET' || !init.method)) {
        if (inflightFetches.has(canonical)) {
            const response = await inflightFetches.get(canonical);
            return response.clone(); 
        }
        
        const fetchPromise = originalFetch(canonical, init);
        
        inflightFetches.set(canonical, fetchPromise);
        
        const cleanup = () => {
            if (inflightFetches.get(canonical) === fetchPromise) {
                inflightFetches.delete(canonical);
            }
        };
        fetchPromise.then(() => {
            setTimeout(() => {
                if (inflightFetches.get(canonical) === fetchPromise) {
                    inflightFetches.delete(canonical);
                }
            }, 1000);
        }, cleanup);
        
        try {
            const response = await fetchPromise;
            return response.clone();
        } catch (err) {
            cleanup();
            throw err;
        }
    }
    
    return originalFetch.call(this, input, init);
};

async function loadObjectUrl(canonical) {
    if (objectUrlCache.has(canonical)) {
        return objectUrlCache.get(canonical);
    }
    if (objectUrlPromises.has(canonical)) {
        return objectUrlPromises.get(canonical);
    }
    const promise = window.fetch(canonical)
        .then(res => {
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            return res.blob();
        })
        .then(blob => {
            if (!window.FastLoadConfig.imageMergeEnabled) {
                return null;
            }
            const objectUrl = URL.createObjectURL(blob);
            objectUrlCache.set(canonical, objectUrl);
            while (objectUrlCache.size > MAX_OBJECT_URLS) {
                const firstKey = objectUrlCache.keys().next().value;
                URL.revokeObjectURL(objectUrlCache.get(firstKey));
                objectUrlCache.delete(firstKey);
            }
            return objectUrl;
        })
        .finally(() => {
            if (objectUrlPromises.get(canonical) === promise) {
                objectUrlPromises.delete(canonical);
            }
        });
    objectUrlPromises.set(canonical, promise);
    return promise;
}

// 3. 对其他插件透明的虚拟化 Image src 劫持
Object.defineProperty(HTMLImageElement.prototype, 'src', {
    // 【透明化修改】：当其他插件读取 img.src 时，返回它设置的原始路径（如 ./view...），而不是内存中的 blob: 地址
    get() {
        if (this._originalSrc) {
            try {
                // 模拟原生行为：.src 属性查询时自动补全为绝对 URL
                return new URL(this._originalSrc, window.location.href).href;
            } catch (e) {
                return this._originalSrc;
            }
        }
        return originalGetSrc.call(this);
    },
    set(val) {
        if (!window.FastLoadConfig.imageMergeEnabled) {
            delete this._originalSrc;
            originalSetSrc.call(this, val);
            return;
        }
        
        // 保存原始写入路径，用于伪装
        this._originalSrc = val;

        if (typeof val !== 'string' || (!val.includes('/view') && !val.includes('/api/view'))) {
            originalSetSrc.call(this, val);
            return;
        }
        
        const canonical = canonicalizeUrl(val);
        if (canonical) {
            if (objectUrlCache.has(canonical)) {
                originalSetSrc.call(this, objectUrlCache.get(canonical));
                return;
            }
            
            loadObjectUrl(canonical)
            .then(objectUrl => {
                if (this._originalSrc !== val) return;
                if (!objectUrl) {
                    originalSetSrc.call(this, val);
                    return;
                }
                originalSetSrc.call(this, objectUrl);
            })
            .catch(() => {
                if (this._originalSrc === val) {
                    originalSetSrc.call(this, val);
                }
            });
            return;
        }
        originalSetSrc.call(this, val);
    }
});

// 【透明化修改】：劫持 getAttribute，当其他插件查询 img.getAttribute("src") 时，返回原始相对路径
Element.prototype.getAttribute = function (name) {
    if (name === "src" && this instanceof HTMLImageElement && this._originalSrc) {
        return this._originalSrc;
    }
    return originalGetAttribute.apply(this, arguments);
};

// 4. 暴露给 iframe 的桥接接口
window.FastLoadImageBridge = {
    async fetch(urlStr, init) {
        return await window.fetch(urlStr, init);
    },
    async getObjectUrl(val) {
        const canonical = canonicalizeUrl(val);
        if (!canonical || !window.FastLoadConfig.imageMergeEnabled) {
            return val;
        }
        const objectUrl = await loadObjectUrl(canonical);
        return objectUrl || val;
    }
};
