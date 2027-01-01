(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.CinewireDependencies = api;
})(typeof window !== 'undefined' ? window : globalThis, function () {
  'use strict';

  function createScriptLoader({ src, readGlobal, createScript, appendScript }) {
    if (!src || typeof readGlobal !== 'function' ||
        typeof createScript !== 'function' || typeof appendScript !== 'function') {
      throw new TypeError('A script URL and loader functions are required.');
    }

    let pending = null;
    return function loadScript() {
      const current = readGlobal();
      if (current) return Promise.resolve(current);
      if (pending) return pending;

      pending = new Promise((resolve, reject) => {
        const script = createScript();
        script.src = src;
        script.async = true;
        script.onload = () => {
          const loaded = readGlobal();
          if (loaded) resolve(loaded);
          else reject(new Error('Script loaded without exposing its expected global.'));
        };
        script.onerror = () => reject(new Error('Unable to load script: ' + src));
        appendScript(script);
      }).catch((error) => {
        pending = null;
        throw error;
      });
      return pending;
    };
  }

  return { createScriptLoader };
});
