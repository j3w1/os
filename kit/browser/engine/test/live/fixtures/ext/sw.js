const VERSION = 'v1';
console.log('ce-fixture sw started', VERSION);
console.error('ce-fixture sw deliberate error', VERSION);
setTimeout(() => { throw new Error(`ce-fixture sw deliberate exception ${VERSION}`); }, 0);
