const { test } = require("node:test");
const assert = require("node:assert/strict");
const artist = require("../static/artist-library.js");

test("card caption only shows localized name and available score", () => {
  const item = {
    name: "artist", nickname: "别名", score: 0.743, count: 82834, fav_count: 69,
    rating: { up: 7, down: 2 }, categories: ["Anime Coloring", "Unique"]
  };
  assert.deepEqual(artist.cardCaption(item, "zh"), { title: "别名", score: "74%" });
  assert.deepEqual(artist.cardCaption({ ...item, score: 0 }, "en"), { title: "artist", score: "0%" });
  assert.deepEqual(artist.cardCaption({ ...item, score: null }, "bilingual"), { title: "别名 / artist", score: "" });
  assert.deepEqual(artist.cardCaption({ name: "local" }, "zh"), { title: "local", score: "" });
});

test("fixed list recognizes weights and protects complete directory triggers", () => {
  const special = ["d@i", "@@@", "ryou@ryou", "@est@"];
  assert.deepEqual(artist.names("by A, (@Name:1.2), @d@i@B, @@@@, @ryou@ryou, @@est@, @a, @a/b, @a.", special),
    ["A", "Name", "d@i", "B", "@@@", "ryou@ryou", "@est@", "a/b", "a."]);
  assert.deepEqual(artist.names("@a@b, @tomatto (@ma!), @a, @z (abc, def), @Q"), ["a", "b", "tomatto (@ma!)", "z (abc, def)", "Q"]);
});

test("append preserves authored text and counts only new full triggers", () => {
  const source = "by NaMe , (@a:1.2), @d@i";
  const items = ["A", "a.", "d@i", "name", "A.", "a/b"].map(trigger => ({ trigger, name: "display" }));
  assert.deepEqual(artist.append(source, items, ["d@i"]), { text: source + ", @a., @a/b", added: 2 });
  assert.deepEqual(artist.append("@a, ", [{ trigger: "b" }]), { text: "@a, @b", added: 1 });
  assert.throws(() => artist.append("@a", [{ trigger: "c".repeat(20000) }]), /20,000|20000/);
});
