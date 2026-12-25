const test = require('node:test');
const assert = require('node:assert/strict');
const { artworkLinks: links, work } = require('./artwork-record.cjs');

test('all original requests carry the displayed version and cannot address a numeric record alone', () => {
  const a = work(7), b = work(8), ref = a.artwork_ref;
  assert.equal(links.image(a), '/api/images/7?artwork=' + ref);
  assert.equal(links.image(a, 'thumbnail'), '/api/images/7/thumbnail?artwork=' + ref);
  assert.equal(links.history(a, 'reveal'), '/api/history/7/reveal?artwork=' + ref);
  assert.equal(links.history(a, 'file'), '/api/history/7?mode=file&artwork=' + ref);
  assert.deepEqual(links.asInput(a), { image_id: 7, artwork: ref });
  assert.deepEqual(links.selection([a, b]), { image_ids: [7, 8], artworks: { 7: ref, 8: b.artwork_ref } });
  const restored = work(7, { artwork_ref: ref.replace(/^a+/, 'b'.repeat(32)) });
  assert.notEqual(links.image(restored), links.image(a));
  assert.throws(() => links.selection([a, restored]), /作品版本/);
  for (const stale of [{ id: 7 }, { id: '../8', artwork_ref: ref }, work(7, { artwork_ref: ref + '&mode=file' })]) {
    assert.equal(links.image(stale), '');
    assert.throws(() => links.selection([a, stale]), /作品版本/);
    assert.throws(() => links.history(stale, 'record'), /作品版本/);
    assert.throws(() => links.asInput(stale), /作品版本/);
  }
});

test('folder writes and membership responses must carry the collection and the matching work identity', () => {
  const id = 'a'.repeat(32) + '.' + 'e'.repeat(32), record = work(4);
  const response = { collection_id: id, items: [{ id: record.id, folder_ids: ['one'] }] };
  assert.throws(() => links.membershipUpdates(response, id), /作品版本/);
  const other = 'f'.repeat(32) + record.artwork_ref.slice(32);
  assert.throws(() => links.membershipUpdates({ ...response, artworks: { 4: other } }, id), /资料库/);
  for (const bad of [undefined, null, '', id.slice(1), id + '&x=1']) {
    assert.throws(() => links.collectionWrite(bad, 'DELETE'), /资料库/);
  }
});

test('an unverified original is never fetched, but the saved record can be removed offline', () => {
  const unknown = work(7, { original: { status: 'unverified', reason: '未知来源' } });
  assert.equal(links.unavailable(unknown), '未知来源');
  assert.equal(links.image(unknown), '');
  assert.equal(links.image(unknown, 'thumbnail'), '');
  assert.throws(() => links.history(unknown, 'file'), /未知来源/);
  assert.throws(() => links.history(unknown, 'reveal'), /未知来源/);
  assert.throws(() => links.asInput(unknown), /未知来源/);
  assert.equal(links.history(unknown, 'record'), '/api/history/7?mode=record&artwork=' + unknown.artwork_ref);
});

test('legacy works use one versioned preview for browsing without granting access to the original', () => {
  const record = work(7, {
    original: { status: 'unverified', code: 'legacy', reason: '旧记录缺少生成时的原件证明' },
    preview: { status: 'missing', retryable: false },
    filename: 'lake.png',
  });
  const expected = '/api/images/7/legacy-preview?artwork=' + record.artwork_ref;
  assert.equal(links.image(record, 'thumbnail'), expected);
  assert.equal(links.image(record), expected);
  assert.equal(links.imageLabel(record), record.filename);
  assert.doesNotMatch(links.imageLabel(record, '', true), /原图|全尺寸|本地|旧版/);
  assert.ok(links.unavailable(record));
  assert.throws(() => links.asInput(record));
  assert.throws(() => links.history(record, 'file'));
  assert.throws(() => links.history(record, 'reveal'));
  assert.equal(links.image({ ...record, artwork_ref: 'invalid' }), '');
  assert.equal(links.image({ ...record, preview: { status: 'ready' } }),
    '/api/images/7/preview?artwork=' + record.artwork_ref);
  for (const code of ['environment', 'mismatch', 'read_failed', 'unknown']) {
    assert.equal(links.image({ ...record, original: { status: 'unverified', code } }), '');
  }
});

test('eligible older works keep cached thumbnails and use the normal versioned original actions', () => {
  const row = work(7, { original: { status: 'unverified', code: 'legacy' },
    legacy_access: true, preview: { status: 'unverified' } });
  const ref = row.artwork_ref, thumb = '/api/images/7/legacy-preview?artwork=' + ref;
  assert.equal(links.image(row, 'thumbnail'), thumb);
  assert.equal(links.image(row), '/api/images/7?artwork=' + ref);
  assert.equal(links.isLegacyPreview(row), false);
  assert.equal(links.history(row, 'file'), '/api/history/7?mode=file&artwork=' + ref);
  assert.equal(links.history(row, 'reveal'), '/api/history/7/reveal?artwork=' + ref);
  assert.deepEqual(links.asInput(row), { image_id: 7, artwork: ref });
  assert.equal(links.useLocalPreview(row), true);
  assert.equal(links.useLocalPreview(row), false);
  assert.equal(links.image(row), thumb);
  assert.equal(links.isLegacyPreview(row), true);
  assert.equal(links.unavailable(row), '');
  assert.equal(links.retryLegacyOriginal(row), true);
  assert.equal(links.image(row), '/api/images/7?artwork=' + ref);
  assert.equal(links.image({ ...row, original: { status: 'unverified', code: 'mismatch' } }), '');
});

test('a trusted local preview may be displayed while all original-only actions still require their own proof', () => {
  const local = work(7, { original: { status: 'unverified', reason: '旧记录' }, preview: { status: 'ready' } });
  const preview = '/api/images/7/preview?artwork=' + local.artwork_ref;
  assert.equal(links.image(local), preview);
  assert.equal(links.image(local, 'thumbnail'), '/api/images/7/thumbnail?artwork=' + local.artwork_ref);
  assert.throws(() => links.asInput(local), /旧记录/);
  assert.throws(() => links.history(local, 'file'), /旧记录/);
  assert.throws(() => links.history(local, 'reveal'), /旧记录/);
  const online = work(7, { preview: { status: 'ready' } });
  assert.equal(links.image(online), '/api/images/7?artwork=' + online.artwork_ref);
  assert.equal(links.useLocalPreview(online), true);
  assert.equal(links.image(online), preview);
  assert.equal(links.useLocalPreview(online), false);
  assert.equal(links.useLocalPreview(work(1, { preview: { status: 'missing' } })), false);
  assert.equal(links.image(work(7, { preview: { status: 'ready', prefer_local: true } })), preview);
  assert.equal(links.previewUrl(online, 'retry'), '/api/images/7/preview/retry?artwork=' + local.artwork_ref);
  assert.throws(() => links.previewUrl({ id: 7 }, 'retry'), /作品版本/);
});
