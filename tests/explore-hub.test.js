const test = require('node:test');
const assert = require('node:assert/strict');
const { create, STUDIOS, TOPICS } = require('../public/assets/explore-hub.js');

function makeApi(overrides = {}) {
  const calls = [];
  async function api(path) {
    calls.push(path);
    if (overrides[path]) return overrides[path](path);
    if (path.startsWith('/genre/')) {
      return { genres: [{ id: 28, name: 'Action' }, { id: 12, name: 'Adventure' }] };
    }
    if (path.startsWith('/person/popular')) {
      return {
        results: [
          {
            id: 1,
            name: 'Ada Actor',
            profile_path: '/ada.jpg',
            popularity: 88.4,
            known_for: [{ title: 'Big Film' }, { name: 'Hit Series' }],
          },
          {
            id: 2,
            name: 'No Image',
            profile_path: null,
            popularity: 20,
            known_for: [{ title: 'Fallback Film', poster_path: '/fallback.jpg' }],
          },
        ],
      };
    }
    if (path.startsWith('/discover/movie')) {
      const query = path.split('?')[1] || '';
      return {
        total_results: 1234,
        results: [{ title: 'Top Movie', backdrop_path: '/backdrop.jpg', poster_path: '/poster.jpg' }],
      };
    }
    if (path.startsWith('/discover/tv')) {
      return {
        total_results: 456,
        results: [{ name: 'Top Series', backdrop_path: null, poster_path: '/tvposter.jpg' }],
      };
    }
    throw new Error('unexpected path ' + path);
  }
  return { api, calls };
}

test('load returns four normalised lanes with images and stats', async () => {
  const { api } = makeApi();
  const hub = create({ api, now: () => new Date('2027-01-01T00:00:00Z') });
  const model = await hub.load('movie', 'en');
  assert.equal(model.hasError, false);
  const byKey = Object.fromEntries(model.lanes.map((lane) => [lane.key, lane]));
  assert.deepEqual(Object.keys(byKey), ['genres', 'studios', 'actors', 'topics']);

  assert.equal(byKey.genres.items[0].name, 'Action');
  assert.equal(byKey.genres.items[0].imagePath, '/backdrop.jpg');
  assert.equal(byKey.genres.items[0].count, 1234);
  assert.equal(byKey.genres.items[0].discoverQuery, 'with_genres=28&sort_by=popularity.desc');

  assert.equal(byKey.studios.items.length, STUDIOS.movie.length);
  assert.equal(byKey.studios.items[0].discoverQuery, 'with_companies=174&sort_by=popularity.desc');
  assert.equal(byKey.studios.items[0].imagePath, '/backdrop.jpg');

  assert.equal(byKey.actors.items[0].name, 'Ada Actor');
  assert.equal(byKey.actors.items[0].imagePath, '/ada.jpg');
  assert.equal(byKey.actors.items[0].imageType, 'profile');
  assert.equal(byKey.actors.items[0].popularity, 88);
  assert.deepEqual(byKey.actors.items[0].knownFor, ['Big Film', 'Hit Series']);
  assert.equal(byKey.actors.items[1].imagePath, '/fallback.jpg');

  assert.equal(byKey.topics.items.length, TOPICS.movie.length);
  assert.equal(byKey.topics.items[0].nameByLang.de, 'Geheimtipps');
  assert.ok(byKey.topics.items[2].discoverQuery.includes('primary_release_date.gte=2026-01-01'));
  assert.ok(byKey.topics.items[2].discoverQuery.includes('primary_release_date.lte=2027-01-01'));
});

test('tv mode uses network filters and tv topic queries', async () => {
  const { api, calls } = makeApi();
  const hub = create({ api, now: () => new Date('2027-01-01T00:00:00Z') });
  const model = await hub.load('tv', 'de');
  const byKey = Object.fromEntries(model.lanes.map((lane) => [lane.key, lane]));
  assert.equal(byKey.studios.items[0].discoverQuery, 'with_networks=49&sort_by=popularity.desc');
  assert.equal(byKey.topics.items[0].nameByLang.de, 'Bingeworthy');
  assert.ok(byKey.topics.items[2].discoverQuery.includes('first_air_date.gte=2026-01-01'));
  assert.ok(calls.includes('/genre/tv/list'));
  assert.ok(calls.includes('/discover/tv?with_networks=49&sort_by=popularity.desc&page=1'));
});

test('loads are cached per mode and language, and imageUrl uses the right width', async () => {
  const { api, calls } = makeApi();
  const hub = create({ api });
  const first = await hub.load('movie', 'en');
  const count = calls.length;
  const second = await hub.load('movie', 'en');
  assert.equal(second, first);
  assert.equal(calls.length, count);
  assert.ok(hub.imageUrl({ imagePath: '/a.jpg', imageType: 'backdrop' }) === 'https://image.tmdb.org/t/p/w780/a.jpg');
  assert.ok(hub.imageUrl({ imagePath: '/a.jpg', imageType: 'profile' }) === 'https://image.tmdb.org/t/p/w342/a.jpg');
  assert.equal(hub.imageUrl({ imagePath: null }), '');
});

test('a failed lane maps to failed and is retried on the next load', async () => {
  let failActors = true;
  let actorCalls = 0;
  const { api } = makeApi({
    '/person/popular?page=1': () => {
      actorCalls += 1;
      if (failActors) throw new Error('network');
      return {
        results: [{ id: 9, name: 'Retry Actor', profile_path: '/retry.jpg', popularity: 10, known_for: [] }],
      };
    },
  });
  const hub = create({ api });
  const first = await hub.load('movie', 'en');
  const actors = first.lanes.find((lane) => lane.key === 'actors');
  assert.equal(first.hasError, true);
  assert.equal(actors.failed, true);
  assert.deepEqual(actors.items, []);

  failActors = false;
  const second = await hub.load('movie', 'en');
  const secondActors = second.lanes.find((lane) => lane.key === 'actors');
  assert.equal(second.hasError, false);
  assert.equal(secondActors.failed, false);
  assert.equal(secondActors.items[0].name, 'Retry Actor');
  assert.equal(actorCalls, 2);

  const third = await hub.load('movie', 'en');
  assert.equal(third, second);
  assert.equal(actorCalls, 2);
});

test('one failed discover card degrades the card and is retried on the next load', async () => {
  const broken = '/discover/movie?with_genres=28&sort_by=popularity.desc&page=1';
  let failAction = true;
  let actionCalls = 0;
  const { api } = makeApi({
    [broken]: () => {
      actionCalls += 1;
      if (failAction) throw new Error('missing');
      return {
        total_results: 321,
        results: [{ title: 'Recovered Movie', backdrop_path: '/recovered.jpg' }],
      };
    },
  });
  const hub = create({ api });
  const first = await hub.load('movie', 'en');
  const genres = first.lanes.find((lane) => lane.key === 'genres');
  assert.equal(first.hasError, false);
  assert.equal(first.partial, true);
  assert.equal(genres.failed, false);
  assert.equal(genres.partial, true);
  assert.equal(genres.items[0].name, 'Action');
  assert.equal(genres.items[0].imagePath, null);
  assert.equal(genres.items[0].count, null);
  assert.equal(genres.items[1].imagePath, '/backdrop.jpg');
  assert.equal(actionCalls, 2);

  failAction = false;
  const second = await hub.load('movie', 'en');
  const secondGenres = second.lanes.find((lane) => lane.key === 'genres');
  assert.equal(second.partial, false);
  assert.equal(secondGenres.partial, false);
  assert.equal(secondGenres.items[0].imagePath, '/recovered.jpg');
  assert.equal(secondGenres.items[0].count, 321);
  assert.equal(actionCalls, 3);

  const third = await hub.load('movie', 'en');
  assert.equal(third, second);
  assert.equal(actionCalls, 3);
});

test('a lane fails when every discover request for that lane fails', async () => {
  const { api } = makeApi({
    '/discover/movie?with_genres=28&sort_by=popularity.desc&page=1': () => { throw new Error('down'); },
    '/discover/movie?with_genres=12&sort_by=popularity.desc&page=1': () => { throw new Error('down'); },
  });
  const hub = create({ api });
  const model = await hub.load('movie', 'en');
  const genres = model.lanes.find((lane) => lane.key === 'genres');
  assert.equal(model.hasError, true);
  assert.equal(genres.failed, true);
  assert.deepEqual(genres.items, []);
});
