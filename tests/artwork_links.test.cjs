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
  for (const stale of [{ id: 7 }, { id: '../8', artwork_ref: ref }, work(7, { artwork_ref: ref + '&mode=file' })]) {
    assert.equal(links.image(stale), '');
    assert.throws(() => links.selection([a, stale]), /作品版本/);
    assert.throws(() => links.history(stale, 'record'), /作品版本/);
    assert.throws(() => links.asInput(stale), /作品版本/);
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
