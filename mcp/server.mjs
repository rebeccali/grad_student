import { execFile } from "node:child_process";
import { pathToFileURL } from "node:url";
import { promisify } from "node:util";
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { z } from "zod";

const SSH_TIMEOUT_MS = 10_000;
const run = promisify(execFile);

function shellQuote(word) {
  return "'" + word.replaceAll("'", "'\"'\"'") + "'";
}

export function sshCli(env, execute = run) {
  const target = env.GRAD_STUDENT_SSH_TARGET;
  const program = env.GRAD_STUDENT_REMOTE_CLI || "grad_student";
  if (!target || !/^[a-zA-Z0-9_][\w-]*@[a-zA-Z0-9][\w.-]*$/.test(target)) {
    throw new Error("Set GRAD_STUDENT_SSH_TARGET to the SSH user@host.");
  }

  return async (args) => {
    const command = [program, ...args].map(shellQuote).join(" ");
    let stdout;
    try {
      ({ stdout } = await execute("/usr/bin/ssh", [
        "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", "ConnectTimeout=5", target, command,
      ], {
        timeout: SSH_TIMEOUT_MS,
        killSignal: "SIGKILL",
        maxBuffer: 16 * 1024 * 1024,
        encoding: "utf8",
      }));
    } catch (error) {
      if (error.code === "ERR_CHILD_PROCESS_STDIO_MAXBUFFER") {
        throw new Error("The server response was too large. Request fewer results or pages.");
      }
      if (error.killed || error.signal === "SIGKILL") {
        throw new Error("SSH request to the library server timed out after 10 seconds.");
      }
      const detail = error.stderr?.trim();
      if (error.code === 255 || error.code === "ENOENT") {
        throw new Error(`SSH could not connect to the library server.${detail ? " " + detail : ""}`);
      }
      if (error.code === 127) {
        throw new Error("grad_student was not found on the library server. Check GRAD_STUDENT_REMOTE_CLI.");
      }
      throw new Error(detail || "grad_student failed on the library server.");
    }
    try {
      return JSON.parse(stdout);
    } catch {
      throw new Error("grad_student returned invalid JSON. Check the remote CLI installation.");
    }
  };
}

const nonempty = z.string().trim().min(1).refine((value) => !value.includes("\0"), "NUL is not allowed.");
const positive = z.int().positive();

function textBlock(text) {
  return { type: "text", text };
}

function citation(paper, page) {
  return `[@${paper.citekey || paper.paper_id}, p. ${page}]`;
}

function pageLabel(page) {
  return page.label && page.label !== String(page.page) ? ` (label ${page.label})` : "";
}

export function createServer(callCli) {
  const server = new McpServer({ name: "grad-student", version: "0.1.0" }, { instructions: "These tools search Rebecca's own paper library: her Zotero papers on the Mac mini, not the web. Use them when she says \"my library\", \"my papers\", \"in Zotero\", \"using my paper library\", \"grad student\", or names a paper she has. If she says \"on the web\", \"online\", or \"the internet\", do not use these tools. If a research question gives no hint, ask one short question first: search her library, the web, or both?" });
  function tool(name, description, inputSchema, handler) {
    server.registerTool(name, {
      description, inputSchema, annotations: { readOnlyHint: true },
    }, async (args) => {
      try {
        return { content: await handler(args) };
      } catch (error) {
        return { isError: true, content: [textBlock(error.message)] };
      }
    });
  }

  tool("search", "Search Rebecca's own paper library for keyword passages with citations. Use only when she asks about her library, or after she picks the library when asked.", {
    words: nonempty,
    n: positive.default(10),
    collection: nonempty.optional(),
    all: z.boolean().optional().describe("Ignore the configured collection scope."),
  }, async ({ words, n, collection, all }) => {
    const args = ["search", "--json", "-n", String(n)];
    if (collection !== undefined) args.push(`--collection=${collection}`);
    if (all) args.push("--all");
    const result = await callCli([...args, "--", words]);
    const hits = result.results.map((hit) =>
      `${citation(hit, hit.page)}${pageLabel(hit)} | ${hit.title}\n${hit.snippet}`);
    return [textBlock([`Papers in scope: ${result.papers_in_scope}`, ...hits].join("\n\n")
      + (hits.length ? "" : "\nNo matches."))];
  });

  tool("pages", "Read Rebecca's own paper library: up to 10 extracted PDF pages. Use only when she asks about her library, or after she picks the library when asked. Page numbers are 1-based.", {
    paper: nonempty.describe("Paper ID or citekey"),
    from: positive,
    to: positive.optional().describe("Inclusive last page. Omit for one page."),
  }, async ({ paper, from, to }) => {
    const range = to === undefined ? String(from) : `${from}-${to}`;
    const result = await callCli(["pages", "--json", "--", paper, range]);
    return [textBlock(result.pages.map((page) =>
      `${citation(result, page.page)}${pageLabel(page)}\n${page.text || "(No extracted text.)"}`).join("\n\n"))];
  });

  tool("show_page", "Read Rebecca's own paper library: show a PDF page as an image and optionally box a quote. Use only when she asks about her library, or after she picks the library when asked. Page numbers are 1-based.", {
    paper: nonempty.describe("Paper ID or citekey"),
    page: positive,
    quote: nonempty.optional(),
  }, async ({ paper, page, quote }) => {
    const args = ["page-image", "--json"];
    if (quote !== undefined) args.push(`--quote=${quote}`);
    const result = await callCli([...args, "--", paper, String(page)]);
    const status = result.quote_found === null ? "" : result.quote_found
      ? " Quote found and boxed." : " Quote not found.";
    return [
      textBlock(`${citation(result, result.page)}${pageLabel(result)}.${status}`),
      { type: "image", mimeType: "image/png", data: result.png_base64 },
    ];
  });

  return server;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const server = createServer(sshCli(process.env));
  await server.connect(new StdioServerTransport());
}
