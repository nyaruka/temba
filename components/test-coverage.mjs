// Code coverage of the source by the tests, measured by instrumenting the TypeScript source itself (istanbul), so
// every count is for a real statement, function or branch of the source rather than mapped back from compiled code.
//
// Each source file is instrumented once, by the dev server, and that instrumentation's maps of its statements,
// functions and branches stay here. Browsers only send back their counters, which are added up as each test file
// finishes, so the work and memory of collecting coverage don't grow with the number of test files.
//
// Lines can be left out with `c8 ignore next [n]` or between `c8 ignore start` and `c8 ignore stop` comments.

import * as path from 'path';
import { createInstrumenter } from 'istanbul-lib-instrument';
import libCoverage from 'istanbul-lib-coverage';
import libReport from 'istanbul-lib-report';
import reports from 'istanbul-reports';

const COVERAGE_DIR = 'coverage';

const instrumenter = createInstrumenter({
  esModules: true,
  produceSourceMap: false,
  parserPlugins: [
    'typescript',
    'decorators-legacy',
    'classProperties',
    'classPrivateProperties',
    'classPrivateMethods'
  ]
});

// the source of each instrumented file and the coverage of it, keyed by its path
const files = new Map();

/**
 * A dev server plugin that instruments the covered source, which must come before the plugin that compiles it
 */
export const instrumentPlugin = {
  name: 'instrument',
  transform(context) {
    if (!context.path.startsWith('/src/') || !context.path.endsWith('.ts')) {
      return;
    }

    const filename = path.resolve(`.${context.path}`);
    const body = instrumenter.instrumentSync(context.body, filename);
    files.set(filename, {
      source: context.body,
      coverage: instrumenter.lastFileCoverage()
    });
    return { body };
  }
};

// adds the counters of a test file to those so far
const addCounts = (counts) => {
  for (const [filename, { s, f, b }] of Object.entries(counts)) {
    const file = files.get(filename);
    if (!file) {
      continue;
    }
    const { coverage } = file;
    for (const id in s) coverage.s[id] += s[id];
    for (const id in f) coverage.f[id] += f[id];
    for (const id in b) b[id].forEach((n, i) => (coverage.b[id][i] += n));
  }
};

/**
 * Collects the counters on the given page, one test file at a time: the runner reuses pages, navigating each to a
 * blank page when its test file is done, which is when that test file's counters are taken
 */
export const collectCoverage = (page) => {
  const goto = page.goto.bind(page);

  page.goto = async (url, ...args) => {
    if (url === 'about:blank') {
      const counts = await page.evaluate(() =>
        Object.fromEntries(
          Object.entries(window.__coverage__ || {}).map(
            ([filename, { s, f, b }]) => [filename, { s, f, b }]
          )
        )
      );
      addCounts(counts);
    }
    return goto(url, ...args);
  };
};

// the lines c8 ignore comments leave out of the given source
const ignoredLines = (source) => {
  const ignored = new Set();
  const lines = source.split('\n');
  let start = null;

  lines.forEach((line, i) => {
    const num = i + 1;
    const comment = line.match(/c8 ignore (next|start|stop)(?:\s+(\d+))?/);
    if (start !== null) {
      ignored.add(num);
    }
    if (!comment) {
      return;
    }
    const [, kind, count] = comment;
    if (kind === 'start') {
      start = num;
    } else if (kind === 'stop') {
      start = null;
    } else {
      for (let n = 1; n <= (count ? parseInt(count, 10) : 1); n++) {
        ignored.add(num + n);
      }
    }
  });
  return ignored;
};

// leaves the statements, functions and branches that start on the given lines out of the given coverage
const ignore = (coverage, lines) => {
  const drop = (map, counts) => {
    for (const id of Object.keys(map)) {
      const loc = map[id].loc || map[id];
      if (lines.has(loc.start.line)) {
        delete map[id];
        delete counts[id];
      }
    }
  };
  drop(coverage.statementMap, coverage.s);
  drop(coverage.fnMap, coverage.f);
  drop(coverage.branchMap, coverage.b);
};

/**
 * Writes the lcov report (coverage/lcov.info and an html one beside it)
 */
export const writeCoverage = () => {
  const coverageMap = libCoverage.createCoverageMap();

  for (const { source, coverage } of files.values()) {
    ignore(coverage, ignoredLines(source));
    coverageMap.addFileCoverage(coverage);
  }

  const context = libReport.createContext({ dir: COVERAGE_DIR, coverageMap });
  reports.create('lcov').execute(context);

  const { lines } = coverageMap.getCoverageSummary();
  console.log(`\nCode coverage: ${lines.pct}% of lines in ${files.size} files`);
};
