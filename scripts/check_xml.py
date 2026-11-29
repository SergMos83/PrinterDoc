import asyncio
import aiohttp

async def main():
    ip = "169.254.164.85"
    url = f"http://{ip}/DevMgmt/ProductLogsDyn.xml"
    
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            text = await response.text()
            # Печатаем первые 3000 символов, чтобы понять структуру
            print(text[:3000])

if __name__ == "__main__":
    asyncio.run(main())