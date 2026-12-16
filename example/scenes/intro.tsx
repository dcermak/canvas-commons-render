import {Circle, makeScene2D} from '@canvas-commons/2d';
import {createRef, waitFor} from '@canvas-commons/core';

export default makeScene2D(function* (view) {
  view.fill('#101820');
  const dot = createRef<Circle>();
  view.add(<Circle ref={dot} x={-200} width={120} height={120} fill={'#30ba78'} />);
  yield* dot().position.x(200, 1);
  yield* waitFor(0.5);
});
