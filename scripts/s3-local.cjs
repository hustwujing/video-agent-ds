const path = require("node:path");
const data = process.env.XIAOBAI_DATA;
const S3 = require(path.join(data, "s3-runtime/node_modules/s3rver"));
const server = new S3({
  address: "127.0.0.1",
  port: 19000,
  directory: path.join(data, "s3-store"),
  configureBuckets: [{ name: "xiaobai-ds" }],
  silent: true,
});
server.run().catch(() => { process.exitCode = 1; });
