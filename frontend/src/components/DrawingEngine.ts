import {
  ISeriesPrimitive,
  ISeriesPrimitivePaneRenderer,
  ISeriesPrimitivePaneView,
  SeriesAttachedParameter,
  Time,
} from 'lightweight-charts';

// Points for drawing
export interface Point {
  time: Time;
  price: number;
}

export interface TrendlineStyleOptions {
  color?: string;
  lineWidth?: number;
  dashed?: boolean;
  extendBars?: number;
}

export class LineRenderer implements ISeriesPrimitivePaneRenderer {
  _p1: { x: number; y: number } | null = null;
  _p2: { x: number; y: number } | null = null;
  _options: TrendlineStyleOptions;

  constructor(
    p1: { x: number; y: number } | null,
    p2: { x: number; y: number } | null,
    options: TrendlineStyleOptions = {}
  ) {
    this._p1 = p1;
    this._p2 = p2;
    this._options = options;
  }

  draw(target: any) {
    if (!this._p1 || !this._p2) return;
    
    target.useBitmapCoordinateSpace((scope: any) => {
      const ctx = scope.context;
      const x1 = Math.round(this._p1!.x * scope.horizontalPixelRatio);
      const y1 = Math.round(this._p1!.y * scope.verticalPixelRatio);
      const x2 = Math.round(this._p2!.x * scope.horizontalPixelRatio);
      const y2 = Math.round(this._p2!.y * scope.verticalPixelRatio);

      ctx.save();
      ctx.beginPath();
      if (this._options.dashed) {
        const dash = Math.round(6 * scope.horizontalPixelRatio);
        const gap = Math.round(4 * scope.horizontalPixelRatio);
        ctx.setLineDash([dash, gap]);
      }
      ctx.moveTo(x1, y1);
      ctx.lineTo(x2, y2);
      ctx.strokeStyle = this._options.color || '#3b82f6';
      // Scale line width too
      const baseWidth = this._options.lineWidth ?? 2;
      ctx.lineWidth = Math.max(baseWidth * scope.horizontalPixelRatio, 1.5);
      ctx.stroke();
      ctx.restore();
    });
  }
}

export class LineView implements ISeriesPrimitivePaneView {
  _source: TrendlinePrimitive;

  constructor(source: TrendlinePrimitive) {
    this._source = source;
  }

  zOrder(): 'normal' | 'top' | 'bottom' {
    return 'top';
  }

  renderer(): ISeriesPrimitivePaneRenderer | null {
    const p1 = this._source._p1;
    const p2 = this._source._p2;
    
    if (!p1 || !p2 || !this._source.chart || !this._source.series) return null;

    const timeScale = this._source.chart.timeScale();
    const x1 = timeScale.timeToCoordinate(p1.time);
    const x2 = timeScale.timeToCoordinate(p2.time);
    const y1 = this._source.series.priceToCoordinate(p1.price);
    const y2 = this._source.series.priceToCoordinate(p2.price);

    if (x1 === null || x2 === null || y1 === null || y2 === null) return null;

    const extendBars = this._source._options.extendBars ?? 0;
    let p2Out = { x: x2, y: y2 };
    if (extendBars > 0) {
      const l1 = timeScale.coordinateToLogical(x1);
      const l2 = timeScale.coordinateToLogical(x2);
      if (l1 !== null && l2 !== null && l2 > l1) {
        const xExt = timeScale.logicalToCoordinate(l2 + extendBars);
        if (xExt !== null) {
          const yExt = y2 + ((y2 - y1) / (l2 - l1)) * extendBars;
          p2Out = { x: xExt, y: yExt };
        }
      }
    }

    return new LineRenderer({ x: x1, y: y1 }, p2Out, this._source._options);
  }
}

export class TrendlinePrimitive implements ISeriesPrimitive {
  _p1: Point | null = null;
  _p2: Point | null = null;
  _options: TrendlineStyleOptions;
  chart: any = null;
  series: any = null;
  _view: LineView;

  constructor(p1: Point, p2: Point, options: TrendlineStyleOptions = {}) {
    this._p1 = p1;
    this._p2 = p2;
    this._options = options;
    this._view = new LineView(this);
  }

  attached(param: SeriesAttachedParameter<Time>) {
    this.chart = param.chart;
    this.series = param.series;
    this.requestUpdate();
  }

  detached() {
    this.chart = null;
    this.series = null;
  }

  paneViews() {
    return [this._view];
  }

  updateAllViews() {}

  updatePoints(p1: Point | null, p2: Point | null) {
    if (p1) this._p1 = p1;
    if (p2) this._p2 = p2;
    this.requestUpdate();
  }

  requestUpdate() {
    if (this.chart) {
      try {
        this.chart.timeScale().applyOptions({}); // forces a redraw
      } catch {}
    }
  }
}

export interface ZoneBoxOptions {
  fillColor: string;
  borderColor: string;
  label?: string;
  extendBars?: number;
}

class ZoneBoxRenderer implements ISeriesPrimitivePaneRenderer {
  _x1: number;
  _x2: number;
  _y1: number;
  _y2: number;
  _options: ZoneBoxOptions;

  constructor(x1: number, x2: number, y1: number, y2: number, options: ZoneBoxOptions) {
    this._x1 = x1;
    this._x2 = x2;
    this._y1 = y1;
    this._y2 = y2;
    this._options = options;
  }

  draw(target: any) {
    target.useBitmapCoordinateSpace((scope: any) => {
      const ctx = scope.context;
      const left = Math.round(Math.min(this._x1, this._x2) * scope.horizontalPixelRatio);
      const right = Math.round(Math.max(this._x1, this._x2) * scope.horizontalPixelRatio);
      const top = Math.round(Math.min(this._y1, this._y2) * scope.verticalPixelRatio);
      const bottom = Math.round(Math.max(this._y1, this._y2) * scope.verticalPixelRatio);
      const width = Math.max(4, right - left);
      const height = Math.max(4, bottom - top);

      ctx.save();
      ctx.fillStyle = this._options.fillColor;
      ctx.fillRect(left, top, width, height);

      ctx.strokeStyle = this._options.borderColor;
      ctx.lineWidth = Math.max(1.2 * scope.horizontalPixelRatio, 1.2);
      ctx.setLineDash([Math.round(4 * scope.horizontalPixelRatio), Math.round(3 * scope.horizontalPixelRatio)]);
      ctx.strokeRect(left, top, width, height);

      if (this._options.label) {
        const fontSize = Math.round(10 * scope.verticalPixelRatio);
        ctx.font = `600 ${fontSize}px sans-serif`;
        ctx.fillStyle = this._options.borderColor;
        ctx.textAlign = 'right';
        ctx.textBaseline = 'middle';
        ctx.fillText(this._options.label, right - Math.round(6 * scope.horizontalPixelRatio), top + height / 2);
      }
      ctx.restore();
    });
  }
}

class ZoneBoxView implements ISeriesPrimitivePaneView {
  _source: ZoneBoxPrimitive;

  constructor(source: ZoneBoxPrimitive) {
    this._source = source;
  }

  zOrder(): 'normal' | 'top' | 'bottom' {
    return 'bottom';
  }

  renderer(): ISeriesPrimitivePaneRenderer | null {
    const s = this._source;
    if (!s.chart || !s.series) return null;
    const timeScale = s.chart.timeScale();
    const x1 = timeScale.timeToCoordinate(s._startTime);
    const x2Base = timeScale.timeToCoordinate(s._endTime);
    const y1 = s.series.priceToCoordinate(s._highPrice);
    const y2 = s.series.priceToCoordinate(s._lowPrice);
    if (x1 === null || x2Base === null || y1 === null || y2 === null) return null;

    let x2 = x2Base;
    const extendBars = s._options.extendBars ?? 0;
    if (extendBars > 0) {
      const l2 = timeScale.coordinateToLogical(x2Base);
      if (l2 !== null) {
        const xExt = timeScale.logicalToCoordinate(l2 + extendBars);
        if (xExt !== null) x2 = xExt;
      }
    }
    return new ZoneBoxRenderer(x1, x2, y1, y2, s._options);
  }
}

export class ZoneBoxPrimitive implements ISeriesPrimitive {
  _startTime: Time;
  _endTime: Time;
  _lowPrice: number;
  _highPrice: number;
  _options: ZoneBoxOptions;
  chart: any = null;
  series: any = null;
  _view: ZoneBoxView;

  constructor(startTime: Time, endTime: Time, lowPrice: number, highPrice: number, options: ZoneBoxOptions) {
    this._startTime = startTime;
    this._endTime = endTime;
    this._lowPrice = lowPrice;
    this._highPrice = highPrice;
    this._options = options;
    this._view = new ZoneBoxView(this);
  }

  attached(param: SeriesAttachedParameter<Time>) {
    this.chart = param.chart;
    this.series = param.series;
  }

  detached() {
    this.chart = null;
    this.series = null;
  }

  paneViews() {
    return [this._view];
  }

  updateAllViews() {}
}
