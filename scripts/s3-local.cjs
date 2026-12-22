"use strict";

const { timingSafeEqual } = require("node:crypto");
const http = require("node:http");
const path = require("node:path");
const header = "x-xiaobai-local-store";

async function start() {
  const token = process.env.XIAOBAI_S3_LOCAL_STORE_TOKEN;
  if (typeof token !== "string" || !/^[0-9a-f]{64}$/.test(token)) {
    throw new Error("invalid local storage authentication configuration");
  }
  const expected = Buffer.from(token, "ascii");
  const data = process.env.XIAOBAI_DATA;
  const S3 = require(path.join(data, "s3-runtime/node_modules/s3rver"));
  const storage = new S3({
    directory: path.join(data, "s3-store"),
    configureBuckets: [{ name: "xiaobai-ds" }],
    silent: true,
  });
  await storage.configureBuckets();
  const dispatch = storage.callback();

  function handle(request, response) {
    const value = request.headers[header];
    if (typeof value !== "string" || !/^[0-9a-f]{64}$/.test(value)
        || !timingSafeEqual(Buffer.from(value, "ascii"), expected)
        || !request.headers.authorization?.startsWith("AWS4-HMAC-SHA256 ")) {
      response.writeHead(403, { "Content-Length": "0", Connection: "close" });
      response.end();
      return;
    }
    // Never pass the extra secret to S3rver, its metadata store or request logging.
    delete request.headers[header];
    for (let i = 0; i < request.rawHeaders.length; i += 2) {
      if (request.rawHeaders[i].toLowerCase() === header) {
        request.rawHeaders.splice(i, 2);
        break;
      }
    }
    if (request.headers.expect) response.writeContinue();
    dispatch(request, response);
  }

  const server = http.createServer(handle);
  server.on("checkContinue", handle);
  server.on("checkExpectation", handle);
  server.on("error", () => { process.exitCode = 1; });
  server.listen(19000, "127.0.0.1");
}

start().catch(() => { process.exitCode = 1; });
