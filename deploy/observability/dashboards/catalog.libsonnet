// Catalog service: objectives, traffic, saturation, traces and logs on one page.
//
// Uses the data source UIDs provisioned in ../grafana/provisioning/datasources and the metric
// names the service exports (see the README's Observability section).
local g = import 'github.com/grafana/grafonnet/gen/grafonnet-v13.0.0/main.libsonnet';

local dashboard = g.dashboard;
local row = g.panel.row;
local stat = g.panel.stat;
local timeSeries = g.panel.timeSeries;
local table = g.panel.table;
local logs = g.panel.logs;
local prometheus = g.query.prometheus;
local loki = g.query.loki;
local tempo = g.query.tempo;

local datasources = { prometheus: 'prometheus', loki: 'loki', tempo: 'tempo' };

// Selectors. The objectives always cover every API route; the other panels follow the
// dashboard's route filter.
local job = 'job="ebag-catalog"';
local allApi = job + ',route=~"/api/.*"';
local api = job + ',route=~"$route"';
local requests = 'http_server_request_duration_seconds_count';
local buckets = 'http_server_request_duration_seconds_bucket';

local promQuery(expr, legend='') =
  prometheus.new(datasources.prometheus, expr)
  + prometheus.withLegendFormat(legend);

local thresholds(steps) =
  // steps: [[value or null, color], ...] from lowest to highest.
  [{ value: s[0], color: s[1] } for s in steps];

local statPanel(title, description, expr, unit, steps, decimals=null) =
  stat.new(title)
  + stat.panelOptions.withDescription(description)
  + stat.queryOptions.withTargets([promQuery(expr) + prometheus.withInstant(true)])
  + stat.standardOptions.withUnit(unit)
  + (if decimals != null then stat.standardOptions.withDecimals(decimals) else {})
  + stat.standardOptions.thresholds.withMode('absolute')
  + stat.standardOptions.thresholds.withSteps(thresholds(steps))
  + stat.options.withColorMode('background')
  + stat.options.withGraphMode('none')
  + stat.gridPos.withW(6)
  + stat.gridPos.withH(4);

local graph(title, description, targets, unit, width=12) =
  timeSeries.new(title)
  + timeSeries.panelOptions.withDescription(description)
  + timeSeries.queryOptions.withTargets(targets)
  + timeSeries.standardOptions.withUnit(unit)
  + timeSeries.fieldConfig.defaults.custom.withFillOpacity(10)
  + timeSeries.fieldConfig.defaults.custom.withShowPoints('never')
  + timeSeries.options.legend.withDisplayMode('table')
  + timeSeries.options.legend.withPlacement('right')
  + timeSeries.options.legend.withCalcs(['mean', 'max'])
  + timeSeries.options.tooltip.withMode('multi')
  + timeSeries.gridPos.withW(width)
  + timeSeries.gridPos.withH(8);

// A dashed red line at the given value, e.g. an objective.
local targetLine(value) =
  timeSeries.fieldConfig.defaults.custom.thresholdsStyle.withMode('dashed')
  + timeSeries.standardOptions.thresholds.withMode('absolute')
  + timeSeries.standardOptions.thresholds.withSteps(thresholds([[null, 'transparent'], [value, 'red']]));

local traceTable(title, description, query) =
  table.new(title)
  + table.panelOptions.withDescription(description)
  + table.queryOptions.withTargets([
    tempo.new(datasources.tempo, query, [])
    + tempo.withQueryType('traceql')
    + tempo.withTableType('traces')
    + tempo.withLimit(20),
  ])
  + table.gridPos.withW(12)
  + table.gridPos.withH(9);

local logPanel(title, description, expr) =
  logs.new(title)
  + logs.panelOptions.withDescription(description)
  + logs.queryOptions.withTargets([loki.new(datasources.loki, expr)])
  + logs.options.withShowTime(true)
  + logs.options.withWrapLogMessage(true)
  + logs.options.withEnableLogDetails(true)
  + logs.options.withSortOrder('Descending')
  + logs.gridPos.withW(12)
  + logs.gridPos.withH(10);

// Places panels left to right on Grafana's 24-column grid, by their own width and height.
// A row panel always starts a new line. (grafonnet's wrapPanels mis-places empty rows.)
local layout(panels) =
  std.foldl(
    function(acc, p)
      local w = p.gridPos.w;
      local h = p.gridPos.h;
      local newLine = p.type == 'row' || acc.x + w > 24;
      local x = if newLine then 0 else acc.x;
      local y = if newLine then acc.y + acc.h else acc.y;
      {
        panels: acc.panels + [p + { gridPos+: { x: x, y: y } }],
        x: x + w,
        y: y,
        h: if newLine then h else std.max(acc.h, h),
      },
    panels,
    { panels: [], x: 0, y: 0, h: 0 },
  ).panels;

// 5xx share of all API requests over 30 days (0 when nothing failed).
local errorRatio30d =
  '(sum(increase(%(r)s{%(s)s,status_code=~"5.."}[30d])) or vector(0)) / sum(increase(%(r)s{%(s)s}[30d]))'
  % { r: requests, s: allApi };

local quantile(q, selector, by='') =
  'histogram_quantile(%s, sum by (le%s) (rate(%s{%s}[$__rate_interval])))'
  % [q, if by == '' then '' else ', ' + by, buckets, selector];

local objectives = [
  row.new('Objectives (30 days)'),
  statPanel(
    'Availability',
    'Share of API requests that did not fail with a 5xx over the last 30 days. Objective: 99.9%.',
    '1 - (%s)' % errorRatio30d,
    'percentunit',
    [[null, 'red'], [0.999, 'green']],
    decimals=3,
  ),
  statPanel(
    'Error budget left',
    'Part of the 30-day error budget (0.1% of requests) not yet used. Below 0 the objective is missed.',
    '1 - (%s) / 0.001' % errorRatio30d,
    'percentunit',
    [[null, 'red'], [0, 'orange'], [0.25, 'green']],
    decimals=1,
  ),
  statPanel(
    'Read latency p95',
    '95th percentile of API read (GET) latency over the last 5 minutes. Objective: under 300ms.',
    'histogram_quantile(0.95, sum by (le) (rate(%s{%s,method="GET"}[5m])))' % [buckets, allApi],
    's',
    [[null, 'green'], [0.3, 'red']],
  ),
  statPanel(
    'Firing alerts',
    'Catalog alerts currently firing in Prometheus (rules in deploy/prometheus/alerts.yml).',
    'count(ALERTS{alertstate="firing",alertname=~"EbagCatalog.*"}) or vector(0)',
    'none',
    [[null, 'green'], [1, 'red']],
  ),
];

local traffic = [
  row.new('Traffic'),
  graph(
    'Requests per second',
    'API requests per second, by route template.',
    [promQuery('sum by (route) (rate(%s{%s}[$__rate_interval]))' % [requests, api], '{{route}}')],
    'reqps',
  ),
  graph(
    'Responses by status',
    'API responses per second, by HTTP status code.',
    [promQuery('sum by (status_code) (rate(%s{%s}[$__rate_interval]))' % [requests, api], '{{status_code}}')],
    'reqps',
  )
  + timeSeries.fieldConfig.defaults.custom.stacking.withMode('normal'),
  graph(
    'Latency',
    'API latency percentiles. Dots are exemplars: individual slow requests, linked to their traces.',
    [
      promQuery(quantile('0.50', api), 'p50'),
      promQuery(quantile('0.95', api), 'p95') + prometheus.withExemplar(true),
      promQuery(quantile('0.99', api), 'p99'),
    ],
    's',
  )
  + targetLine(0.3),
  graph(
    '5xx error ratio',
    'Share of API requests failing with a 5xx, by route. Budget: 0.1% over 30 days.',
    [promQuery(
      'sum by (route) (rate(%(r)s{%(s)s,status_code=~"5.."}[$__rate_interval])) / sum by (route) (rate(%(r)s{%(s)s}[$__rate_interval]))'
      % { r: requests, s: api },
      '{{route}}'
    )],
    'percentunit',
  ),
  graph(
    'Latency p95 by route',
    '95th percentile latency of each route.',
    [promQuery(quantile('0.95', api, 'route'), '{{route}}')],
    's',
    width=24,
  )
  + targetLine(0.3),
];

local saturation = [
  row.new('Saturation'),
  graph(
    'Requests in flight',
    'Requests being handled right now, per instance.',
    [promQuery('sum by (instance) (http_server_active_requests{%s})' % job, '{{instance}}')],
    'short',
    width=6,
  ),
  graph(
    'Database connections',
    'Connections of the request pool in use and idle, against the most it opens. Requests wait for a connection once in use reaches the maximum.',
    [
      promQuery('sum by (state) (db_pool_connections{%s})' % job, '{{state}}'),
      promQuery('sum(db_pool_max_connections{%s})' % job, 'max'),
    ],
    'short',
    width=6,
  ),
  graph(
    'CPU',
    'CPU used by the service process, in cores.',
    [promQuery('sum by (instance) (rate(process_cpu_seconds_total{%s}[$__rate_interval]))' % job, '{{instance}}')],
    'short',
    width=6,
  ),
  graph(
    'Memory',
    'Resident memory of the service process.',
    [promQuery('sum by (instance) (process_resident_memory_bytes{%s})' % job, '{{instance}}')],
    'bytes',
    width=6,
  ),
];

local traces = [
  row.new('Traces'),
  traceTable(
    'Slow requests',
    'Requests that took longer than 300ms. Click a trace ID to open it.',
    '{resource.service.name="ebag-catalog" && kind=server && duration > 300ms}',
  ),
  traceTable(
    'Failed requests',
    'Requests whose span has an error status (5xx responses and unhandled errors).',
    '{resource.service.name="ebag-catalog" && kind=server && status=error}',
  ),
];

local logPanels = [
  row.new('Logs'),
  logPanel(
    'Warnings and errors',
    'Service log records at WARNING or above. Expand a line and follow trace_id to its trace.',
    '{service="api", level=~"WARNING|ERROR|CRITICAL"}',
  ),
  logPanel(
    'Audit trail',
    'Writes allowed and refused (logger app.audit).',
    '{service="api", logger="app.audit"}',
  ),
];

dashboard.new('eBag Catalog')
+ dashboard.withUid('ebag-catalog')
+ dashboard.withDescription('Catalog service: objectives, traffic, saturation, traces and logs.')
+ dashboard.withTags(['ebag', 'catalog'])
+ dashboard.withTimezone('browser')
+ dashboard.withRefresh('10s')
+ dashboard.time.withFrom('now-1h')
+ dashboard.graphTooltip.withSharedCrosshair()
+ dashboard.withVariables([
  g.dashboard.variable.query.new('route')
  + g.dashboard.variable.query.withDatasource('prometheus', datasources.prometheus)
  + g.dashboard.variable.query.queryTypes.withLabelValues('route', '%s{%s}' % [requests, allApi])
  + g.dashboard.variable.query.withRefresh('time')
  + g.dashboard.variable.query.selectionOptions.withMulti(true)
  + g.dashboard.variable.query.selectionOptions.withIncludeAll(true, customAllValue='/api/.*')
  + g.dashboard.variable.query.withSort(1),
])
+ dashboard.withPanels(
  layout(objectives + traffic + saturation + traces + logPanels)
)
