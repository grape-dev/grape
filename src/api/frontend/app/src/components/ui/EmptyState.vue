<template>
  <div class="wb-emp" role="status">
    <div class="wb-emp-art" aria-hidden="true">
      <svg v-if="kind === 'search'" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 240">
        <defs>
          <radialGradient :id="`${uid}-base`" cx="50%" cy="50%" r="50%">
            <stop offset="0" stop-color="var(--illus-aura)" stop-opacity=".56" />
            <stop offset=".55" stop-color="var(--illus-aura-soft)" stop-opacity=".36" />
            <stop offset="1" stop-color="var(--illus-aura-fade)" stop-opacity="0" />
          </radialGradient>
          <linearGradient :id="`${uid}-card`" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" stop-color="var(--illus-search-card-1)" />
            <stop offset="1" stop-color="var(--illus-search-card-2)" />
          </linearGradient>
          <linearGradient :id="`${uid}-lens`" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0" stop-color="var(--illus-search-lens-1)" />
            <stop offset="1" stop-color="var(--illus-search-lens-2)" />
          </linearGradient>
        </defs>
        <ellipse cx="160" cy="198" rx="118" ry="22" :fill="`url(#${uid}-base)`" />
        <ellipse cx="160" cy="190" rx="86" ry="11" fill="var(--illus-shadow)" opacity=".22" />
        <g transform="translate(140 112) rotate(-5)">
          <rect x="-42" y="-58" width="84" height="112" rx="13" fill="var(--illus-base)" />
          <rect x="-46" y="-62" width="84" height="112" rx="13" :fill="`url(#${uid}-card)`" />
          <rect x="-46" y="-62" width="84" height="112" rx="13" fill="none" stroke="var(--illus-search-card-border)" stroke-width="2" />
          <rect x="-30" y="-40" width="44" height="8" rx="4" fill="var(--illus-search-line-1)" />
          <rect x="-30" y="-20" width="52" height="7" rx="3.5" fill="var(--illus-search-line-2)" />
          <rect x="-30" y="-2" width="40" height="7" rx="3.5" fill="var(--illus-search-line-2)" />
          <rect x="-30" y="16" width="30" height="7" rx="3.5" fill="var(--illus-search-line-3)" />
        </g>
        <circle cx="210" cy="148" r="38" fill="var(--illus-shadow)" opacity=".18" />
        <line x1="235" y1="174" x2="259" y2="199" stroke="var(--illus-search-handle)" stroke-width="14" stroke-linecap="round" />
        <circle cx="208" cy="146" r="34" :fill="`url(#${uid}-lens)`" stroke="var(--illus-search-ring)" stroke-width="10" />
        <circle cx="208" cy="146" r="26" fill="none" stroke="var(--illus-highlight)" stroke-width="3" opacity=".7" />
        <path d="M192 136 a20 20 0 0 1 14 -10" fill="none" stroke="var(--illus-highlight)" stroke-width="4.5" stroke-linecap="round" opacity=".85" />
        <path d="M84 78l2.6 7.2 7.2 2.6-7.2 2.6-2.6 7.2-2.6-7.2-7.2-2.6 7.2-2.6z" fill="var(--illus-search-sparkle)" />
      </svg>
      <svg v-else xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 240">
        <defs>
          <radialGradient :id="`${uid}-base`" cx="50%" cy="50%" r="50%">
            <stop offset="0" stop-color="var(--illus-aura)" stop-opacity=".56" />
            <stop offset=".55" stop-color="var(--illus-aura-soft)" stop-opacity=".36" />
            <stop offset="1" stop-color="var(--illus-aura-fade)" stop-opacity="0" />
          </radialGradient>
          <linearGradient :id="`${uid}-list`" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" stop-color="var(--illus-empty-sheet-1)" />
            <stop offset="1" stop-color="var(--illus-empty-sheet-2)" />
          </linearGradient>
          <linearGradient :id="`${uid}-row`" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0" stop-color="var(--illus-empty-row-1)" />
            <stop offset="1" stop-color="var(--illus-empty-row-2)" />
          </linearGradient>
        </defs>
        <ellipse cx="160" cy="198" rx="118" ry="22" :fill="`url(#${uid}-base)`" />
        <ellipse cx="160" cy="190" rx="88" ry="11" fill="var(--illus-shadow)" opacity=".22" />
        <rect x="112" y="60" width="104" height="118" rx="18" fill="var(--illus-base)" />
        <rect x="106" y="52" width="108" height="120" rx="18" :fill="`url(#${uid}-list)`" />
        <path d="M122 54 H196" fill="none" stroke="var(--illus-highlight)" stroke-width="3" stroke-linecap="round" opacity=".7" />
        <circle cx="132" cy="82" r="6" fill="var(--illus-empty-dot-1)" />
        <rect x="146" y="77" width="44" height="9" rx="4.5" :fill="`url(#${uid}-row)`" />
        <circle cx="132" cy="110" r="6" fill="var(--illus-empty-dot-2)" />
        <rect x="146" y="105" width="36" height="9" rx="4.5" :fill="`url(#${uid}-row)`" />
        <circle cx="132" cy="138" r="6" fill="var(--illus-empty-dot-3)" />
        <rect x="146" y="133" width="26" height="9" rx="4.5" fill="var(--illus-empty-tail)" />
      </svg>
    </div>
    <h4 class="wb-emp-title">{{ title }}</h4>
    <p v-if="desc" class="wb-emp-desc">{{ desc }}</p>
    <div v-if="$slots.default" class="wb-emp-act"><slot /></div>
  </div>
</template>

<script setup>
import { getCurrentInstance } from 'vue'

defineProps({
  kind: { type: String, default: 'empty' },
  title: { type: String, default: '' },
  desc: { type: String, default: '' },
})

// 同一页面会同时挂多个空态：每个实例的渐变 id 独立，避免 url(#id) 指向隐藏或已卸载的实例
const uid = `wb-emp-${getCurrentInstance().uid}`
</script>