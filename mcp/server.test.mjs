import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import test from "node:test";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";
import { createServer, sshCli } from "./server.mjs";

const env = { GRAD_STUDENT_SSH_TARGET: "reader@server.example" };
const png = "iVBORw0KGgo=";

async function setup(t, execute) {
  const server = createServer(sshCli(env, execute));
  const client = new Client({ name: "test", version: "1" });
  const [clientTransport, serverTransport] = InMemoryTransport.createLinkedPair();
  t.after(async () => {
    await client.close();
    await server.close();
  });
  await server.connect(serverTransport);
  await client.connect(clientTransport);
  return client;
}

test("registers three tools and passes exact arguments over SSH", async (t) => {
  const hostile = "-sea 'ice'; $(printf wrong)";
  const expected = [
    ["grad_student", "search", "--json", "-n", "10", "--collection=-Shelf's papers", "--all", "--", hostile],
    ["grad_student", "pages", "--json", "--", "Invented", "2-3"],
    ["grad_student", "page-image", "--json", "--quote=" + hostile, "--", "ID000001", "2"],
  ];
  const payloads = [
    { papers_in_scope: 14, results: [
      { citekey: "Invented", page: 2, title: "Sample", snippet: "A passage." },
    ] },
    { citekey: "Invented", pages: [{ page: 2, label: "iv", text: "A page." }, { page: 3, text: "" }] },
    { paper_id: "ID000001", page: 2, quote_found: true, png_base64: png },
  ];
  let calls = 0;
  const client = await setup(t, async (file, args, options) => {
    assert.equal(file, "/usr/bin/ssh");
    assert.ok(args.includes("BatchMode=yes"));
    assert.equal(args.at(-2), env.GRAD_STUDENT_SSH_TARGET);
    assert.equal(options.timeout, 10_000);
    // Evaluate only the remote argument quoting, using printf in place of the CLI.
    const words = execFileSync("/bin/sh", ["-c", "printf '%s\\n' " + args.at(-1)], { encoding: "utf8" });
    assert.deepEqual(words.trimEnd().split("\n"), expected[calls]);
    return { stdout: JSON.stringify(payloads[calls++]) };
  });
  assert.deepEqual((await client.listTools()).tools.map((tool) => tool.name), ["search", "pages", "show_page"]);

  const search = await client.callTool({ name: "search", arguments: {
    words: hostile, collection: "-Shelf's papers", all: true,
  } });
  assert.equal(search.content[0].text, "Papers in scope: 14\n\n[@Invented, p. 2] | Sample\nA passage.");

  const pages = await client.callTool({ name: "pages", arguments: { paper: "Invented", from: 2, to: 3 } });
  assert.equal(pages.content[0].text, "[@Invented, p. 2] (label iv)\nA page.\n\n[@Invented, p. 3]\n(No extracted text.)");

  const image = await client.callTool({ name: "show_page", arguments: { paper: "ID000001", page: 2, quote: hostile } });
  assert.deepEqual(image.content, [
    { type: "text", text: "[@ID000001, p. 2]. Quote found and boxed." },
    { type: "image", mimeType: "image/png", data: png },
  ]);
  assert.equal(calls, 3);
});

test("advertises library routing and ask-first rule", async (t) => {
  const client = await setup(t, async () => ({ stdout: "{}" }));
  const instructions = client.getInstructions();
  const tools = (await client.listTools()).tools;
  assert.ok(instructions.includes("Rebecca's own paper library"));
  assert.match(instructions, /ask one short question first/);
  for (const tool of tools) {
    assert.match(tool.description, /Rebecca's own paper library/);
    assert.match(tool.description, /after she picks the library when asked/);
  }
});

for (const [name, error, message] of [
  ["timeout", { killed: true }, /timed out after 10 seconds/],
  ["offline", { code: 255, stderr: "Connection refused\n" }, /SSH could not connect.*Connection refused/],
  ["remote CLI", { code: 2, stderr: "Error: Unknown paper\n" }, /Unknown paper/],
]) {
  test(`reports ${name} as a tool error`, async (t) => {
    const client = await setup(t, async () => { throw error; });
    const result = await client.callTool({ name: "search", arguments: { words: "ice" } });
    assert.equal(result.isError, true);
    assert.match(result.content[0].text, message);
  });
}

test("requires an explicit SSH target", () => {
  assert.throws(() => sshCli({}), /GRAD_STUDENT_SSH_TARGET/);
});
