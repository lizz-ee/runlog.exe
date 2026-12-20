// Build-driver policy only: do not modify dependency files or production code.
const os = require('node:os')
const path = require('node:path')
const { hiddenTestEnvironment } = require('./hidden-test-environment')
Object.assign(process.env, hiddenTestEnvironment(process.env), { GOMAXPROCS: '1', CSC_IDENTITY_AUTO_DISCOVERY: 'false', ELECTRON_BUILDER_COMPRESSION_LEVEL: '0' })
os.setPriority(process.pid, os.constants.priority.PRIORITY_BELOW_NORMAL)

// electron-builder 26.18 exposes file-operation concurrency separately from
// config.concurrency.jobs. Bound that in this process before loading the CLI.
const builderFiles = require('builder-util/out/fs')
if (typeof builderFiles.MAX_FILE_REQUESTS !== 'number') throw new Error('Unsupported builder-util file concurrency interface')
builderFiles.MAX_FILE_REQUESTS = 1
const cli = require.resolve('electron-builder/out/cli/cli.js')
process.argv = [process.execPath, cli, ...process.argv.slice(2)]
require(path.resolve(cli))
