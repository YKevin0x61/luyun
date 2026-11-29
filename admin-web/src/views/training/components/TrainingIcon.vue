<script setup>
/** 培训页的一小组线性图标。避免为了几个符号把整份 SVG 雪碧图搬进页面。 */
defineProps({ name: { type: String, default: 'dot' } })
</script>

<template>
  <svg class="icon" viewBox="0 0 24 24" aria-hidden="true">
    <template v-if="name === 'plus'"><path d="M12 5v14M5 12h14" /></template>
    <template v-else-if="name === 'search'"><circle cx="11" cy="11" r="6.5" /><path d="m16 16 4 4" /></template>
    <template v-else-if="name === 'back'"><path d="m15 5-7 7 7 7" /></template>
    <template v-else-if="name === 'right'"><path d="m9 5 7 7-7 7" /></template>
    <template v-else-if="name === 'down'"><path d="m5 9 7 7 7-7" /></template>
    <template v-else-if="name === 'book'"><path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H20v16H6.5A2.5 2.5 0 0 0 4 21.5z" /><path d="M4 18.5A2.5 2.5 0 0 1 6.5 16H20" /></template>
    <template v-else-if="name === 'gear'"><circle cx="12" cy="12" r="3" /><path d="M12 2v3M12 19v3M4.2 4.2l2.1 2.1M17.7 17.7l2.1 2.1M2 12h3M19 12h3M4.2 19.8l2.1-2.1M17.7 6.3l2.1-2.1" /></template>
    <template v-else-if="name === 'play'"><path d="m9 6 9 6-9 6z" /></template>
    <template v-else-if="name === 'video'"><rect x="3" y="6" width="13" height="12" rx="2" /><path d="m16 10 5-3v10l-5-3z" /></template>
    <template v-else-if="name === 'file'"><path d="M6 3h8l4 4v14H6z" /><path d="M14 3v5h5M9 12h6M9 16h6" /></template>
    <template v-else-if="name === 'help'"><circle cx="12" cy="12" r="9" /><path d="M9.5 9a2.5 2.5 0 1 1 3.4 2.3c-.6.3-.9.8-.9 1.5v.4" /><path d="M12 17h.01" /></template>
    <template v-else-if="name === 'camera'"><path d="M4 8h3l1.5-2h7L17 8h3v11H4z" /><circle cx="12" cy="13" r="3.2" /></template>
    <template v-else-if="name === 'users'"><circle cx="9" cy="8" r="3" /><path d="M3 20a6 6 0 0 1 12 0" /><path d="M16 5.5a3 3 0 0 1 0 5.8M18 20a5 5 0 0 0-2-4" /></template>
    <template v-else-if="name === 'upload'"><path d="M12 16V4M7 9l5-5 5 5" /><path d="M4 16v3h16v-3" /></template>
    <template v-else-if="name === 'download'"><path d="M12 4v12M7 11l5 5 5-5" /><path d="M4 16v3h16v-3" /></template>
    <template v-else-if="name === 'check'"><path d="m5 12 4 4L19 6" /></template>
    <template v-else-if="name === 'lock'"><rect x="5" y="10" width="14" height="10" rx="2" /><path d="M8 10V7a4 4 0 0 1 8 0v3" /></template>
    <template v-else-if="name === 'clock'"><circle cx="12" cy="12" r="9" /><path d="M12 7v5l3 2" /></template>
    <template v-else-if="name === 'alert'"><path d="M12 4 2.8 20h18.4z" /><path d="M12 9v5M12 17h.01" /></template>
    <template v-else-if="name === 'trash'"><path d="M4 7h16M9 7V4h6v3M6 7l1 14h10l1-14" /></template>
    <template v-else-if="name === 'edit'"><path d="m4 20 4-1 11-11-3-3L5 16z" /><path d="m14 7 3 3" /></template>
    <template v-else><circle cx="12" cy="12" r="2" /></template>
  </svg>
</template>
