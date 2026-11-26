import { defineConfig } from '@playwright/test'
export default defineConfig({testDir:'./tests',workers:1,timeout:45000,use:{baseURL:'http://127.0.0.1:5173/travel/',headless:true,launchOptions:{executablePath:'C:/Program Files/Google/Chrome/Application/chrome.exe'},viewport:{width:1440,height:1000}},reporter:[['list'],['json',{outputFile:'../outputs/browser-tests.json'}]]})
