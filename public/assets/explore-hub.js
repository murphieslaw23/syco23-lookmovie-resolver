/* CINEWIRE Explore hub data loader.
 * Loads genre, studio, actor and topic cards from TMDB. Each card has an
 * image, a count or score, and a short detail line. Results are cached per
 * mode and language. Works as a browser classic script
 * (window.CinewireExploreHub) and as a CommonJS module for tests.
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.CinewireExploreHub = factory();
  }
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  const STUDIOS = {
    movie: [
      { id: 174, name: 'Warner Bros. Pictures', param: 'with_companies' },
      { id: 33, name: 'Universal Pictures', param: 'with_companies' },
      { id: 4, name: 'Paramount Pictures', param: 'with_companies' },
      { id: 2, name: 'Walt Disney Pictures', param: 'with_companies' },
      { id: 5, name: 'Columbia Pictures', param: 'with_companies' },
      { id: 420, name: 'Marvel Studios', param: 'with_companies' },
      { id: 3, name: 'Pixar', param: 'with_companies' },
      { id: 41077, name: 'A24', param: 'with_companies' },
      { id: 1632, name: 'Lionsgate', param: 'with_companies' },
      { id: 7, name: 'DreamWorks Pictures', param: 'with_companies' },
    ],
    tv: [
      { id: 49, name: 'HBO', param: 'with_networks' },
      { id: 213, name: 'Netflix', param: 'with_networks' },
      { id: 4, name: 'BBC One', param: 'with_networks' },
      { id: 174, name: 'AMC', param: 'with_networks' },
      { id: 1024, name: 'Prime Video', param: 'with_networks' },
      { id: 88, name: 'FX', param: 'with_networks' },
      { id: 6, name: 'NBC', param: 'with_networks' },
      { id: 16, name: 'CBS', param: 'with_networks' },
      { id: 2739, name: 'Disney+', param: 'with_networks' },
      { id: 2552, name: 'Apple TV', param: 'with_networks' },
    ],
  };

  const TOPICS = {
    movie: [
      {
        id: 'hidden-gems',
        name: ['Hidden gems', 'Geheimtipps'],
        description: ['Highly rated films with a smaller audience', 'Stark bewertete Filme mit kleinerem Publikum'],
        query: 'vote_average.gte=7.2&vote_count.gte=300&vote_count.lte=4000&sort_by=popularity.desc',
      },
      {
        id: 'acclaimed',
        name: ['Critically acclaimed', 'Kritikerlieblinge'],
        description: ['The highest rated films on TMDB', 'Die bestbewerteten Filme auf TMDB'],
        query: 'sort_by=vote_average.desc&vote_count.gte=2000',
      },
      {
        id: 'new-popular',
        name: ['New & popular', 'Neu & beliebt'],
        description: ['Fresh releases people are watching now', 'Neue Filme, die gerade viele sehen'],
        query: (now) => 'primary_release_date.gte=' + oneYearAgo(now)
          + '&primary_release_date.lte=' + isoDate(now)
          + '&vote_count.gte=50&sort_by=popularity.desc',
      },
      {
        id: 'classics',
        name: ['Timeless classics', 'Zeitlose Klassiker'],
        description: ['Great films from 1990 and earlier', 'Große Filme aus 1990 und früher'],
        query: 'primary_release_date.lte=1990-12-31&sort_by=vote_average.desc&vote_count.gte=1000',
      },
      {
        id: 'sci-fi',
        name: ['Sci-fi worlds', 'Sci-Fi-Welten'],
        description: ['Futuristic stories and other worlds', 'Zukunftsgeschichten und andere Welten'],
        query: 'with_genres=878&sort_by=popularity.desc',
      },
    ],
    tv: [
      {
        id: 'binge',
        name: ['Binge-worthy', 'Bingeworthy'],
        description: ['Popular series with strong ratings', 'Beliebte Serien mit starken Bewertungen'],
        query: 'vote_average.gte=7.5&vote_count.gte=1000&sort_by=popularity.desc',
      },
      {
        id: 'acclaimed',
        name: ['Critically acclaimed', 'Kritikerlieblinge'],
        description: ['The highest rated series on TMDB', 'Die bestbewerteten Serien auf TMDB'],
        query: 'sort_by=vote_average.desc&vote_count.gte=1000',
      },
      {
        id: 'new-season',
        name: ['New this season', 'Neu in dieser Staffel'],
        description: ['Fresh series from the last twelve months', 'Neue Serien aus den letzten zwölf Monaten'],
        query: (now) => 'first_air_date.gte=' + oneYearAgo(now) + '&vote_count.gte=20&sort_by=popularity.desc',
      },
      {
        id: 'animation',
        name: ['Animated worlds', 'Animationswelten'],
        description: ['Animated stories for every age', 'Animationsgeschichten für jedes Alter'],
        query: 'with_genres=16&sort_by=popularity.desc',
      },
      {
        id: 'crime',
        name: ['Crime & mystery', 'Krimi & Mystery'],
        description: ['Cases, clues and hidden secrets', 'Fälle, Spuren und dunkle Geheimnisse'],
        query: 'with_genres=80&sort_by=popularity.desc',
      },
    ],
  };

  const IMAGE_BASE = 'https://image.tmdb.org/t/p/';

  function isoDate(date) {
    return date.toISOString().slice(0, 10);
  }

  function oneYearAgo(now) {
    const date = new Date(now.getTime());
    date.setUTCFullYear(date.getUTCFullYear() - 1);
    return isoDate(date);
  }

  function localizedPair(pair, lang) {
    return pair[lang === 'de' ? 1 : 0];
  }

  async function mapLimit(items, limit, worker) {
    const results = new Array(items.length);
    let next = 0;
    async function run() {
      while (next < items.length) {
        const index = next;
        next += 1;
        results[index] = await worker(items[index], index);
      }
    }
    const runners = [];
    for (let i = 0; i < Math.min(limit, items.length); i += 1) runners.push(run());
    await Promise.all(runners);
    return results;
  }

  /**
   * Create the Explore hub loader.
   * @param {object} deps
   * @param {function(string): Promise<object>} deps.api TMDB request helper using the active language.
   * @param {function(): Date=} deps.now Optional clock for relative topic filters.
   */
  function create(deps) {
    const api = deps.api;
    const clock = deps.now || (() => new Date());
    const cache = new Map();
    const pending = new Map();

    async function fetchDiscoverInfo(kind, query, lang) {
      const path = '/discover/' + kind + '?' + query + '&page=1';
      let data;
      try {
        data = await api(path, lang);
      } catch (e) {
        await new Promise((resolve) => setTimeout(resolve, 150));
        data = await api(path, lang);
      }
      const results = Array.isArray(data.results) ? data.results : [];
      const first = results[0] || null;
      return {
        count: Math.max(0, Number(data.total_results) || 0),
        imagePath: first ? (first.backdrop_path || first.poster_path || null) : null,
        topTitle: first ? (first.title || first.name || '') : '',
      };
    }

    async function loadGenreCards(mode, lang) {
      const kind = mode === 'tv' ? 'tv' : 'movie';
      const data = await api('/genre/' + kind + '/list', lang);
      const genres = Array.isArray(data.genres) ? data.genres : [];
      let failures = 0;
      const cards = await mapLimit(genres, 4, async (genre) => {
        const query = 'with_genres=' + encodeURIComponent(String(genre.id)) + '&sort_by=popularity.desc';
        const base = {
          kind: 'genre',
          id: genre.id,
          name: genre.name || '',
          imageType: 'backdrop',
          discoverQuery: query,
        };
        try {
          const info = await fetchDiscoverInfo(kind, query, lang);
          return { ...base, ...info };
        } catch (e) {
          failures += 1;
          return { ...base, imagePath: null, count: null, topTitle: '' };
        }
      });
      if (cards.length && failures === cards.length) throw new Error('genre lane failed');
      return cards;
    }

    async function loadStudioCards(mode, lang) {
      const kind = mode === 'tv' ? 'tv' : 'movie';
      let failures = 0;
      const cards = await mapLimit(STUDIOS[mode] || [], 4, async (studio) => {
        const query = studio.param + '=' + encodeURIComponent(String(studio.id)) + '&sort_by=popularity.desc';
        const base = {
          kind: 'studio',
          id: studio.id,
          name: studio.name,
          imageType: 'backdrop',
          discoverQuery: query,
        };
        try {
          const info = await fetchDiscoverInfo(kind, query, lang);
          return { ...base, ...info };
        } catch (e) {
          failures += 1;
          return { ...base, imagePath: null, count: null, topTitle: '' };
        }
      });
      if (cards.length && failures === cards.length) throw new Error('studio lane failed');
      return cards;
    }

    async function loadTopicCards(mode, now, lang) {
      const kind = mode === 'tv' ? 'tv' : 'movie';
      let failures = 0;
      const cards = await mapLimit(TOPICS[mode] || [], 4, async (topic) => {
        const query = typeof topic.query === 'function' ? topic.query(now) : topic.query;
        const base = {
          kind: 'topic',
          id: topic.id,
          name: localizedPair(topic.name, lang),
          nameByLang: { en: topic.name[0], de: topic.name[1] },
          descriptionByLang: { en: topic.description[0], de: topic.description[1] },
          imageType: 'backdrop',
          discoverQuery: query,
        };
        try {
          const info = await fetchDiscoverInfo(kind, query, lang);
          return { ...base, imagePath: info.imagePath, count: info.count, topTitle: info.topTitle };
        } catch (e) {
          failures += 1;
          return { ...base, imagePath: null, count: null, topTitle: '' };
        }
      });
      if (cards.length && failures === cards.length) throw new Error('topic lane failed');
      return cards;
    }

    async function loadActorCards(lang) {
      const data = await api('/person/popular?page=1', lang);
      const people = Array.isArray(data.results) ? data.results : [];
      return people
        .filter((person) => person && person.id && person.name)
        .map((person) => {
          const known = (Array.isArray(person.known_for) ? person.known_for : []).filter(Boolean);
          const knownFor = known.map((item) => item.title || item.name).filter(Boolean).slice(0, 2);
          const fallbackMedia = known.find((item) => item.poster_path || item.backdrop_path);
          const fallbackPath = fallbackMedia ? (fallbackMedia.poster_path || fallbackMedia.backdrop_path) : null;
          return {
            kind: 'actor',
            id: person.id,
            name: person.name,
            imagePath: person.profile_path || fallbackPath || null,
            imageType: person.profile_path ? 'profile' : 'backdrop',
            popularity: Math.round(Number(person.popularity) || 0),
            knownFor,
          };
        })
        .filter((person) => person.imagePath)
        .slice(0, 16);
    }

    function isPartialCard(card) {
      return !!card && (card.kind === 'genre' || card.kind === 'studio' || card.kind === 'topic')
        && (!card.imagePath || typeof card.count !== 'number');
    }

    async function settleLane(key, loader) {
      try {
        const items = await loader();
        if (!Array.isArray(items) || !items.length) return { key, items: [], failed: true, partial: false };
        return { key, items, failed: false, partial: items.some(isPartialCard) };
      } catch (e) {
        return { key, items: [], failed: true, partial: false };
      }
    }

    async function buildModel(mode, lang) {
      const now = clock();
      const lanes = await Promise.all([
        settleLane('genres', () => loadGenreCards(mode, lang)),
        settleLane('studios', () => loadStudioCards(mode, lang)),
        settleLane('actors', () => loadActorCards(lang)),
        settleLane('topics', () => loadTopicCards(mode, now, lang)),
      ]);
      return {
        mode,
        lang,
        lanes,
        hasError: lanes.some((lane) => lane.failed),
        partial: lanes.some((lane) => lane.partial),
      };
    }

    function load(mode, lang) {
      const key = mode + '|' + lang;
      if (cache.has(key)) return Promise.resolve(cache.get(key));
      if (pending.has(key)) return pending.get(key);
      const request = buildModel(mode, lang).then((model) => {
        pending.delete(key);
        if (!model.hasError && !model.partial) cache.set(key, model);
        return model;
      }, (error) => {
        pending.delete(key);
        throw error;
      });
      pending.set(key, request);
      return request;
    }

    function clearCache() {
      cache.clear();
    }

    function imageUrl(card, size) {
      if (!card || !card.imagePath) return '';
      const width = card.imageType === 'profile' ? 'w342' : (size || 'w780');
      return IMAGE_BASE + width + card.imagePath;
    }

    return {
      load,
      clearCache,
      imageUrl,
      topicsFor: (mode, lang) => (TOPICS[mode] || []).map((topic) => ({
        id: topic.id,
        name: localizedPair(topic.name, lang),
        description: localizedPair(topic.description, lang),
      })),
      studiosFor: (mode) => (STUDIOS[mode] || []).slice(),
    };
  }

  return {
    create,
    STUDIOS,
    TOPICS,
  };
});
