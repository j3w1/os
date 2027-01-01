const VERSION = 'v1';
console.log('om-fixture sw started', VERSION);
console.error('om-fixture sw deliberate error', VERSION);
setTimeout(() => { throw new Error(`om-fixture sw deliberate exception ${VERSION}`); }, 0);
