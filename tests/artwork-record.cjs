const artworkLinks = require('../static/modules/artwork-links.mjs');

function work(id, fields = {}) {
  const artwork_ref = ['a'.repeat(32), id.toString(16).padStart(32, '0'), 'c'.repeat(64)].join('.');
  return { id, artwork_ref, original: { status: 'verified' }, ...fields };
}

module.exports = { artworkLinks, work };
