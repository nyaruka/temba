import '../temba-modules';
import { fixture, expect } from '@open-wc/testing';
import { ActivityChart } from '../src/display/ActivityChart';

const createChart = async (perDay: number): Promise<ActivityChart> => {
  const days = Array.from({ length: 30 }, (_, i) => {
    const day = new Date(2026, 10, i + 1);
    return day.toISOString().slice(0, 10);
  });
  const chart = (await fixture(
    `<temba-activity-chart chart-title="Activity"></temba-activity-chart>`
  )) as ActivityChart;
  chart.data = {
    days,
    series: [
      { label: 'Outgoing', values: days.map(() => perDay) },
      { label: 'Incoming', values: days.map(() => 0) }
    ]
  };
  await chart.updateComplete;
  return chart;
};

// the counts beside the three gridlines, from the bottom up
const axisLabels = (chart: ActivityChart): string[] =>
  Array.from(chart.shadowRoot.querySelectorAll('text[text-anchor="end"]'))
    .slice(0, 3)
    .map((text) => text.textContent.trim());

describe('temba-activity-chart', () => {
  it('abbreviates the counts on its axis', async () => {
    expect(axisLabels(await createChart(800))).to.deep.equal([
      '0',
      '500',
      '1k'
    ]);
    expect(axisLabels(await createChart(2_100_000))).to.deep.equal([
      '0',
      '1.3M',
      '2.5M'
    ]);
    expect(axisLabels(await createChart(3_200_000_000))).to.deep.equal([
      '0',
      '2.5B',
      '5B'
    ]);
  });
});
