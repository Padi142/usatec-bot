/** Returns a function that runs the tasks it's given in the order they came in, at most `parallel` at once. */
export function createQueue(parallel = 1) {
  let free = parallel;
  const waiting: (() => void)[] = [];
  return async <T>(task: () => Promise<T>): Promise<T> => {
    if (free > 0) free--;
    else await new Promise<void>((resolve) => waiting.push(resolve));
    try {
      return await task();
    } finally {
      const next = waiting.shift();
      // The place goes straight to the next one, so nobody can cut in.
      if (next === undefined) free++;
      else next();
    }
  };
}
